"""Tests for contractsentinel.openapi: loading, conversion, compatibility (both directions), drift, generation."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from contractsentinel._server import BackgroundServer, free_port
from contractsentinel.contract import Contract, Interaction
from contractsentinel.matchers import example_of, match
from contractsentinel.openapi import (
    CompatibilityReport,
    Finding,
    OpenAPI,
    OpenAPIError,
    check_compatibility,
    contract_from_openapi,
    drift_check,
    load_spec,
    path_matches_template,
    schema_to_spec,
)

FIXTURES = Path(__file__).parent / "fixtures" / "platform"
SHOP = FIXTURES / "shop.v1.yaml"


@pytest.fixture(scope="module")
def shop() -> OpenAPI:
    return OpenAPI.from_source(SHOP)


def contract(*interactions: dict[str, Any], messages: list[dict[str, Any]] | None = None) -> Contract:
    return Contract.from_dict(
        {"consumer": "web", "provider": "shop", "interactions": list(interactions), "messages": messages or []}
    )


def get(path: str, body: Any = None, *, status: int = 200, iid: str = "it", **request: Any) -> dict[str, Any]:
    response: dict[str, Any] = {"status": status}
    if body is not None:
        response["body"] = body
    return {"id": iid, "request": {"method": "GET", "path": path, **request}, "response": response}


def post(path: str, body: Any, *, status: int = 201, response_body: Any = None, iid: str = "post", **request: Any) -> dict[str, Any]:
    response: dict[str, Any] = {"status": status}
    if response_body is not None:
        response["body"] = response_body
    return {"id": iid, "request": {"method": "POST", "path": path, "body": body, **request}, "response": response}


def findings(report: CompatibilityReport, severity: str | None = None) -> list[tuple[str, str]]:
    return [(f.path, f.rule) for f in report.findings if severity is None or f.severity == severity]


def mini(schema: dict[str, Any], *, request: dict[str, Any] | None = None, components: dict[str, Any] | None = None,
         version: str = "3.0.3") -> dict[str, Any]:
    """A one-operation spec: GET /thing returns ``schema``; POST /thing accepts ``request``."""
    paths: dict[str, Any] = {
        "/thing": {
            "get": {"responses": {"200": {"description": "ok", "content": {"application/json": {"schema": schema}}}}}
        }
    }
    if request is not None:
        paths["/thing"]["post"] = {
            "requestBody": {"required": True, "content": {"application/json": {"schema": request}}},
            "responses": {"204": {"description": "done"}},
        }
    return {"openapi": version, "info": {"title": "t", "version": "1"}, "paths": paths,
            "components": {"schemas": components or {}}}


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def test_load_spec_from_every_kind_of_source(tmp_path: Path) -> None:
    text = SHOP.read_text()
    assert load_spec(SHOP)["info"]["title"] == "Shop API"
    assert load_spec(str(SHOP))["openapi"] == "3.0.3"
    assert load_spec(text)["paths"]
    one_line = json.dumps(yaml.safe_load(text))
    assert load_spec(one_line)["openapi"] == "3.0.3"
    assert load_spec(OpenAPI(SHOP))["info"]["version"] == "1.0.0"
    assert load_spec("openapi: 3.1.0") == {"openapi": "3.1.0"}


def test_load_spec_normalises_yaml_keys_and_dates() -> None:
    spec = load_spec(
        "openapi: 3.0.0\npaths:\n  /a:\n    get:\n      responses:\n        200:\n          description: ok\n"
        "x-date: 2026-01-01\n"
    )
    assert "200" in spec["paths"]["/a"]["get"]["responses"]
    assert spec["x-date"] == "2026-01-01"


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ({"swagger": "2.0"}, "Swagger 2.0"),
        ({"info": {}}, "'openapi' field is missing"),
        ({"openapi": "2.5"}, "unsupported OpenAPI version"),
        ({"openapi": "3.0.0", "paths": []}, "'paths' must be a mapping"),
        ("- just\n- a list\n", "mapping at the top level"),
        ("openapi: [unclosed\n  bad: yaml", "not valid YAML"),
        ("/no/such/file.yaml", "not found"),
        (42, "cannot load"),
    ],
)
def test_load_spec_rejects_bad_input_clearly(source: Any, message: str) -> None:
    with pytest.raises(OpenAPIError, match=message):
        load_spec(source)


def test_load_spec_unreadable_path(tmp_path: Path) -> None:
    with pytest.raises(OpenAPIError, match="cannot read"):
        load_spec(tmp_path)  # a directory


def test_operations_merge_path_level_parameters(shop: OpenAPI) -> None:
    op = shop.find_operation("get", "/products/10")
    assert op is not None and op.operation_id == "getProduct"
    assert [p["name"] for p in op.params("path")] == ["id"]
    assert op.label == "GET /products/{id}"
    assert shop.version == "3.0.3" and shop.title == "Shop API"


def test_find_operation_prefers_literal_paths_and_handles_base_paths(shop: OpenAPI) -> None:
    assert shop.find_operation("GET", "/products/search?q=x").operation_id == "searchProducts"
    assert shop.find_operation("GET", "/v1/products/10").operation_id == "getProduct"
    assert shop.find_operation("GET", "/products/").operation_id == "listProducts"
    assert shop.find_operation("DELETE", "/products/10") is None
    assert shop.find_operation("GET", "/nothing") is None
    assert {o.method for o in shop.operations_for_path("/products")} == {"GET", "POST"}
    assert path_matches_template("/a/{x}/b/{y}", "/a/1/b/2") == {"x": "1", "y": "2"}
    assert path_matches_template("/a/{x}", "/a/1/2") is None


def test_response_lookup_exact_family_default(shop: OpenAPI) -> None:
    spec = mini({"type": "string"})
    spec["paths"]["/thing"]["get"]["responses"].update(
        {"4XX": {"description": "client"}, "default": {"description": "other", "content": {"text/plain": {"schema": {"type": "string"}}}}}
    )
    api = OpenAPI(spec)
    op = api.find_operation("GET", "/thing")
    assert api.response_for(op, 200)[0] == "200"
    assert api.response_for(op, 404)[0] == "4XX"
    assert api.response_for(op, 500)[0] == "default"
    assert api.response_schema(op, 404) is None  # no content
    assert api.response_schema(op, 500, "text/plain") == {"type": "string"}
    assert api.response_schema(op, 500) is None  # JSON not documented for default
    del spec["paths"]["/thing"]["get"]["responses"]["default"]
    api = OpenAPI(spec)
    assert api.response_for(api.find_operation("GET", "/thing"), 500) is None
    assert api.response_schema(api.find_operation("GET", "/thing"), 500) is None


def test_media_type_selection(shop: OpenAPI) -> None:
    spec = mini({"type": "object"})
    content = spec["paths"]["/thing"]["get"]["responses"]["200"]["content"]
    content["application/problem+json"] = content.pop("application/json")
    content["*/*"] = {"schema": {"type": "string"}}
    api = OpenAPI(spec)
    op = api.find_operation("GET", "/thing")
    assert api.response_schema(op, 200) == {"type": "object"}  # JSON family
    assert api.response_schema(op, 200, "application/xml") == {"type": "string"}  # wildcard
    assert api.request_schema(op) is None
    post_op = shop.find_operation("POST", "/products")
    assert shop.request_schema(post_op, "application/json; charset=utf-8") == {"$ref": "#/components/schemas/NewProduct"}
    assert shop.request_schema(post_op, "text/csv") is None


def test_refs_external_missing_and_circular() -> None:
    api = OpenAPI(mini({"$ref": "#/components/schemas/A"}, components={"A": {"$ref": "#/components/schemas/B"},
                                                                         "B": {"$ref": "#/components/schemas/A"}}))
    with pytest.raises(OpenAPIError, match="external"):
        api.resolve_ref("other.yaml#/x")
    with pytest.raises(OpenAPIError, match="does not point"):
        api.resolve_ref("#/components/schemas/Missing")
    with pytest.raises(OpenAPIError, match="circular"):
        api.deref({"$ref": "#/components/schemas/A"})
    assert api.resolve_ref("#/paths/~1thing/get/responses/200/description") == "ok"
    # alias cycles in schemas do not hang: they convert and resolve to "anything"
    schema = api.json_schema({"$ref": "#/components/schemas/A"})
    assert set(schema["$defs"]) == {"A", "B"}
    report = check_compatibility(contract(get("/thing", {"x": 1})), api)
    assert ("$.body.x", "undocumented-field") in findings(report)


# ---------------------------------------------------------------------------
# OAS 3.0 -> JSON Schema 2020-12
# ---------------------------------------------------------------------------


def test_json_schema_converts_oas30_keywords(shop: OpenAPI) -> None:
    api = OpenAPI(mini({"type": "object"}, components={
        "N": {"type": "string", "nullable": True, "enum": ["a", "b"], "example": "a"},
        "Free": {"nullable": True, "description": "anything or null"},
        "Bounds": {"type": "number", "minimum": 0, "exclusiveMinimum": True, "maximum": 10, "exclusiveMaximum": False},
        "Tuple": {"type": "array", "items": [{"type": "string"}, {"type": "integer"}]},
        "RefNull": {"type": "object", "properties": {"p": {"$ref": "#/components/schemas/N", "nullable": True}}},
    }))
    n = api.json_schema({"$ref": "#/components/schemas/N"})["$defs"]["N"]
    assert n == {"type": ["string", "null"], "enum": ["a", "b", None], "examples": ["a"]}
    free = api.json_schema({"$ref": "#/components/schemas/Free"})["$defs"]["Free"]
    assert free == {"anyOf": [{"description": "anything or null"}, {"type": "null"}]}
    bounds = api.json_schema({"$ref": "#/components/schemas/Bounds"})["$defs"]["Bounds"]
    assert bounds == {"type": "number", "exclusiveMinimum": 0, "maximum": 10}
    tup = api.json_schema({"$ref": "#/components/schemas/Tuple"})["$defs"]["Tuple"]
    assert tup["prefixItems"] == [{"type": "string"}, {"type": "integer"}]
    ref_null = api.json_schema({"$ref": "#/components/schemas/RefNull"})["$defs"]["RefNull"]
    assert ref_null["properties"]["p"] == {"anyOf": [{"$ref": "#/$defs/N"}, {"type": "null"}]}
    validator = jsonschema.Draft202012Validator(api.json_schema({"$ref": "#/components/schemas/Bounds"}))
    assert not validator.is_valid(0) and validator.is_valid(10) and validator.is_valid(0.5)


def test_json_schema_discriminator_mapping_and_recursion(shop: OpenAPI) -> None:
    pet = shop.json_schema({"$ref": "#/components/schemas/Pet"})
    assert pet["$defs"]["Pet"]["discriminator"]["mapping"] == {"cat": "#/$defs/Cat", "doggo": "#/$defs/Dog"}
    assert pet["$schema"].endswith("2020-12/schema")
    tree = shop.json_schema({"$ref": "#/components/schemas/Node"})
    validator = jsonschema.Draft202012Validator(tree)
    assert validator.is_valid({"name": "a", "children": [{"name": "b", "children": [{"name": "c"}]}]})
    assert not validator.is_valid({"name": "a", "children": [{"children": []}]})
    original = copy.deepcopy(tree)
    tree["$defs"]["Node"]["required"] = []  # callers get a copy
    assert shop.json_schema({"$ref": "#/components/schemas/Node"}) == original


def test_json_schema_31_and_non_component_refs() -> None:
    spec = mini({"type": "object"}, version="3.1.0")
    spec["paths"]["/thing"]["get"]["responses"]["200"]["content"]["application/json"]["schema"] = {
        "type": "object", "properties": {"a": {"type": ["string", "null"], "exclusiveMinimum": 3}}
    }
    api = OpenAPI(spec)
    nested = api.json_schema({"$ref": "#/paths/~1thing/get/responses/200/content/application~1json/schema"})
    assert list(nested["$defs"]) == ["paths_/thing_get_responses_200_content_application/json_schema"]
    assert nested["$ref"] == "#/$defs/paths_~1thing_get_responses_200_content_application~1json_schema"
    assert jsonschema.Draft202012Validator(nested).is_valid({"a": None})
    assert api.json_schema(True) == {"$schema": "https://json-schema.org/draft/2020-12/schema"}
    assert api.json_schema(False)["not"] == {}


# ---------------------------------------------------------------------------
# Compatibility: operation level
# ---------------------------------------------------------------------------


def test_operation_status_path_query_and_header_checks(shop: OpenAPI) -> None:
    spec = copy.deepcopy(shop.spec)
    spec["paths"]["/products/{id}"]["get"]["parameters"] = [
        {"name": "X-Tenant", "in": "header", "required": True, "schema": {"type": "string"}}
    ]
    report = check_compatibility(
        contract(
            get("/products/1", iid="delete", status=204) | {"request": {"method": "DELETE", "path": "/products/1"}},
            get("/nowhere", iid="nowhere"),
            get("/products/1", iid="teapot", status=418),
            get("/products/abc", iid="bad-id"),
            get("/products/search", iid="search", query={"x": "1"}),
            get("/products", iid="list", query={"limit": "abc", "category": "chairs"}),
            get("/products", iid="list-ok", query={"limit": "5", "category": "lamps"}),
        ),
        spec,
    )
    by_id = {f.interaction_id: f for f in report.errors}
    assert "documented methods: GET" in by_id["delete"].message and by_id["delete"].location == "operation"
    assert "no documented operation matches GET /nowhere" in by_id["nowhere"].message
    assert by_id["teapot"].location == "response.status" and "418 is not documented" in by_id["teapot"].message
    assert by_id["bad-id"].path == "$.path.id" and "'abc' is not of type 'integer'" in by_id["bad-id"].message
    search = [(f.severity, f.path) for f in report.findings if f.interaction_id == "search"]
    assert ("error", "$.query.q") in search and ("warning", "$.query.x") in search
    listing = {f.path for f in report.findings if f.interaction_id == "list"}
    assert listing == {"$.query.limit", "$.query.category"}
    assert not [f for f in report.findings if f.interaction_id == "list-ok"]
    header = [f for f in report.findings if f.location == "request.headers"]
    assert header and header[0].severity == "warning" and header[0].path == "$.headers.X-Tenant"
    assert not report.compatible and report.checked == 7


def test_array_query_parameters_and_family_status() -> None:
    spec = mini({"type": "string"})
    spec["paths"]["/thing"]["get"]["parameters"] = [
        {"name": "ids", "in": "query", "schema": {"type": "array", "items": {"type": "integer"}}}
    ]
    spec["paths"]["/thing"]["get"]["responses"] = {"2XX": {"description": "ok"}}
    good = check_compatibility(contract(get("/thing", query={"ids": ["1", "2"]}, status=202)), spec)
    assert good.compatible, good.to_text()
    bad = check_compatibility(contract(get("/thing", query={"ids": "1,x"})), spec)
    assert [f.path for f in bad.errors] == ["$.query.ids"]


def test_request_body_presence_and_media_type(shop: OpenAPI) -> None:
    report = check_compatibility(
        contract(
            {"id": "no-body", "request": {"method": "POST", "path": "/products"}, "response": {"status": 201}},
            post("/products", "a,b", iid="csv", headers={"Content-Type": "text/csv"}),
            {"id": "get-with-body", "request": {"method": "GET", "path": "/tree", "body": {"x": 1}},
             "response": {"status": 200}},
        ),
        shop,
    )
    by_id = {f.interaction_id: f for f in report.findings}
    assert by_id["no-body"].rule == "required-body"
    assert by_id["csv"].rule == "media-type" and "text/csv" in by_id["csv"].message
    assert by_id["get-with-body"].severity == "warning" and by_id["get-with-body"].rule == "undocumented-body"


def test_response_body_presence_and_media_type(shop: OpenAPI) -> None:
    spec = copy.deepcopy(shop.spec)
    spec["paths"]["/products/{id}"]["get"]["responses"]["404"].pop("content")
    report = check_compatibility(
        contract(
            get("/products/1", {"error": "x"}, status=404, iid="no-content"),
            get("/products/1", iid="xml") | {
                "response": {"status": 200, "headers": {"Content-Type": "application/xml"}, "body": "<a/>"}},
        ),
        spec,
    )
    rules = {f.interaction_id: f.rule for f in report.findings}
    assert rules == {"no-content": "undocumented-body", "xml": "media-type"}


# ---------------------------------------------------------------------------
# Compatibility: response direction (provider sends, consumer reads)
# ---------------------------------------------------------------------------

PRODUCT_OK = {
    "id": {"$type": "integer", "$example": 10},
    "name": {"$type": "string", "$example": "Lamp"},
    "price": {"$type": "number", "$example": 9.5},
    "currency": {"$enum": ["EUR", "USD"], "$example": "EUR"},
    "discount": {"$type": "number", "$optional": True, "$nullable": True},
    "tags": {"$eachLike": {"$type": "string", "$example": "x"}, "$optional": True},
}


def test_compatible_response_and_regression_for_partial_consumer(shop: OpenAPI) -> None:
    # The consumer reads a subset of the fields; required fields it does not read must not be errors.
    partial = {"id": {"$type": "integer", "$example": 10}}
    report = check_compatibility(contract(get("/products/10", PRODUCT_OK), get("/products/11", partial, iid="p")), shop)
    assert report.compatible, report.to_text()
    assert report.findings == []


def test_response_rules(shop: OpenAPI) -> None:
    body = {
        "id": {"$type": "integer", "$example": 10},
        "price": {"$type": "integer", "$example": 10},  # provider: number
        "currency": {"$enum": ["EUR"], "$example": "EUR"},  # provider may send USD
        "discount": {"$type": "number", "$optional": True},  # provider nullable
        "tags": {"$eachLike": {"$type": "string", "$example": "x"}},  # provider may omit
        "colour": {"$type": "string", "$example": "red"},  # undocumented
        "weight": {"$type": "number", "$optional": True},  # undocumented but optional -> warning
        "createdAt": {"$format": "date", "$example": "2026-01-01"},  # format differs -> warning
    }
    report = check_compatibility(contract(get("/products/10", body)), shop)
    errors = findings(report, "error")
    assert ("$.body.price", "type") in errors
    assert ("$.body.currency", "enum") in errors
    assert ("$.body.discount", "nullable") in errors
    assert ("$.body.tags", "provider-may-omit") in errors
    assert ("$.body.colour", "undocumented-field") in errors
    warnings = findings(report, "warning")
    assert ("$.body.weight", "undocumented-field") in warnings
    assert ("$.body.createdAt", "format") in warnings
    messages = {f.path: f.message for f in report.findings}
    assert "provider documents number, but the consumer expects integer" in messages["$.body.price"]
    assert '["USD"]' in messages["$.body.currency"]


def test_response_integer_provider_is_fine_for_number_consumer() -> None:
    api = mini({"type": "object", "required": ["n"], "properties": {"n": {"type": "integer"}}})
    assert check_compatibility(contract(get("/thing", {"n": {"$type": "number", "$example": 1}})), api).compatible
    assert check_compatibility(contract(get("/thing", {"n": {"$like": 1}})), api).compatible
    assert check_compatibility(contract(get("/thing", {"$like": {"n": 1}})), api).compatible


def test_response_enum_literal_writeonly_additional_properties() -> None:
    api = mini({
        "type": "object",
        "required": ["status", "kind", "secret", "level"],
        "properties": {
            "status": {"type": "string", "enum": ["on", "off"]},
            "kind": {"type": "string", "const": "a"},
            "secret": {"type": "string", "writeOnly": True},
            "level": {"type": "string"},
            "labels": {"type": "object", "additionalProperties": {"type": "string"}},
        },
        "patternProperties": {"^x-": {"type": "integer"}},
    })
    report = check_compatibility(contract(get("/thing", {
        "status": "standby",
        "kind": "b",
        "secret": "s",
        "level": {"$enum": ["low", "high"], "$example": "low"},
        "labels": {"team": {"$type": "string", "$example": "a"}},
        "x-rate": {"$type": "integer", "$example": 1, "$optional": True},
    })), api)
    errors = findings(report, "error")
    assert ("$.body.status", "enum") in errors and ("$.body.kind", "enum") in errors
    assert ("$.body.secret", "write-only") in errors
    assert ("$.body.labels.team", "provider-may-omit") in errors
    assert ("$.body.level", "enum") in findings(report, "warning")
    assert not [f for f in report.findings if f.path.startswith("$.body.x-rate")]


def test_response_example_is_validated_for_values_but_not_completeness() -> None:
    api = mini({"type": "object", "required": ["when", "id"], "properties": {
        "when": {"type": "string", "format": "date-time"}, "id": {"type": "integer"}}})
    bad = check_compatibility(contract(get("/thing", {"when": {"$type": "string", "$example": "yesterday"}})), api)
    assert [(f.path, f.rule) for f in bad.errors] == [("$.body.when", "schema")]
    assert "consumer's response example" in bad.errors[0].message


def test_response_arrays_tuples_and_closed_schemas() -> None:
    api = mini({"type": "object", "required": ["items", "pair"], "additionalProperties": False, "properties": {
        "items": {"type": "array", "items": {"type": "object", "required": ["id"], "properties": {"id": {"type": "integer"}}}},
        "pair": {"type": "array", "prefixItems": [{"type": "string"}, {"type": "integer"}]},
    }})
    good = {"items": {"$eachLike": {"id": {"$type": "integer", "$example": 1}}}, "pair": ["a", {"$type": "integer", "$example": 1}]}
    assert check_compatibility(contract(get("/thing", good)), api).compatible
    bad = {"items": {"$eachLike": {"id": {"$type": "string", "$example": "1"}}}, "pair": ["a", "b"], "extra": 1}
    errors = findings(check_compatibility(contract(get("/thing", bad)), api), "error")
    assert ("$.body.items[*].id", "type") in errors
    assert ("$.body.pair[1]", "type") in errors
    assert ("$.body.extra", "undocumented-field") in errors


def test_response_consumer_one_of() -> None:
    api = mini({"type": "object", "required": ["v"], "properties": {"v": {"type": "integer"}}})
    either = {"v": {"$oneOf": [{"$type": "string"}, {"$type": "integer"}]}}
    assert check_compatibility(contract(get("/thing", either)), api).compatible
    neither = {"v": {"$oneOf": [{"$type": "string"}, {"$type": "boolean"}]}}
    report = check_compatibility(contract(get("/thing", neither)), api)
    assert ("$.body.v", "variant") in findings(report, "error")


# ---------------------------------------------------------------------------
# Compatibility: request direction (consumer sends, provider accepts)
# ---------------------------------------------------------------------------


def test_compatible_request(shop: OpenAPI) -> None:
    body = {"name": "Lamp", "price": {"$type": "number", "$example": 9.5}, "currency": {"$enum": ["EUR"], "$example": "EUR"}}
    report = check_compatibility(contract(post("/products", body, response_body=PRODUCT_OK)), shop)
    assert report.compatible, report.to_text()


def test_request_rules(shop: OpenAPI) -> None:
    body = {
        "name": {"$type": "string", "$example": "Lamp", "$optional": True},  # required by provider
        "price": {"$type": "number", "$example": 0},  # exclusiveMinimum 0 -> example rejected
        "currency": {"$enum": ["EUR", "GBP"], "$example": "EUR"},  # GBP not accepted
        "colour": "red",  # additionalProperties false
        "tags": {"$eachLike": 1},  # integers where strings are expected
    }
    report = check_compatibility(contract(post("/products", body)), shop)
    errors = findings(report, "error")
    assert ("$.body.name", "required") in errors
    assert ("$.body.currency", "enum") in errors
    assert ("$.body.colour", "undocumented-field") in errors
    assert ("$.body.tags[*]", "type") in errors
    assert ("$.body.price", "schema") in errors
    missing = check_compatibility(contract(post("/products", {"name": "x", "price": 1.5})), shop)
    assert ("$.body.currency", "required") in findings(missing, "error")
    assert "never sends it" in missing.errors[0].message


def test_request_nulls_types_open_objects_and_read_only() -> None:
    api = mini({"type": "string"}, request={
        "type": "object",
        "required": ["id", "count", "ratio"],
        "properties": {
            "id": {"type": "integer", "readOnly": True},
            "count": {"type": "integer"},
            "ratio": {"type": "number"},
            "note": {"type": "string", "nullable": True},
            "mode": {"type": "string", "enum": ["a", "b"]},
            "when": {"type": "string", "format": "date"},
            "meta": {"type": "object", "additionalProperties": {"type": "integer"}},
        },
    })
    body = {
        "count": {"$type": "number", "$example": 1.5},  # number into integer
        "ratio": {"$type": "integer", "$example": 1},  # integer into number: fine
        "note": {"$type": "string", "$nullable": True, "$example": "x"},  # nullable allowed
        "mode": {"$type": "string", "$example": "a"},  # any string vs enum -> warning
        "when": {"$type": "string", "$example": "2026-01-01"},  # no format declared -> warning
        "meta": {"k": "v"},  # additionalProperties integer
        "extra": 1,  # undocumented, open object -> warning
        "count2": None,
    }
    body.pop("count2")
    report = check_compatibility(contract(post("/thing", body, status=204)), api)
    errors = findings(report, "error")
    assert ("$.body.count", "type") in errors
    assert ("$.body.meta.k", "type") in errors
    assert not [p for p, _ in errors if p in ("$.body.ratio", "$.body.note", "$.body.id")]
    warnings = findings(report, "warning")
    assert ("$.body.mode", "enum") in warnings and ("$.body.when", "format") in warnings
    assert ("$.body.extra", "undocumented-field") in warnings
    null_report = check_compatibility(
        contract(post("/thing", {"count": 1, "ratio": {"$type": "number", "$nullable": True, "$example": 1.0}}, status=204)),
        api,
    )
    assert ("$.body.ratio", "nullable") in findings(null_report, "error")


def test_request_consumer_one_of_must_all_be_accepted() -> None:
    api = mini({"type": "string"}, request={"type": "object", "required": ["v"], "properties": {"v": {"type": "integer"}}})
    body = {"v": {"$oneOf": [{"$type": "integer", "$example": 1}, {"$type": "string"}]}}
    report = check_compatibility(contract(post("/thing", body, status=204)), api)
    assert ("$.body.v", "variant") in findings(report, "error")
    assert "shape 2" in report.errors[0].message


# ---------------------------------------------------------------------------
# oneOf / anyOf / discriminator
# ---------------------------------------------------------------------------


def test_discriminator_mapping_alias_and_implicit_names(shop: OpenAPI) -> None:
    report = check_compatibility(
        contract(
            get("/pets/1", {"petType": "cat", "name": "Tom", "livesLeft": 9}, iid="mapping"),
            get("/pets/2", {"petType": "doggo", "name": "Rex", "barks": True}, iid="mapping-alias"),
            get("/pets/3", {"petType": "Dog", "name": "Rex", "barks": True}, iid="implicit-with-mapping"),
            get("/animals/1", {"kind": "Tiger", "stripes": 40}, iid="implicit"),
        ),
        shop,
    )
    assert report.compatible, report.to_text()


def test_discriminator_selects_variant_and_reports_wrong_fields(shop: OpenAPI) -> None:
    report = check_compatibility(
        contract(
            get("/pets/1", {"petType": "cat", "name": "Tom", "barks": True}, iid="cat-barks"),
            get("/pets/1", {"petType": "fish", "name": "Nemo"}, iid="fish"),
            get("/animals/1", {"kind": "Lion", "stripes": 3}, iid="lion-stripes"),
            get("/pets/1", {"petType": {"$enum": ["cat", "doggo"], "$example": "cat"}, "name": "x", "livesLeft": 1},
                iid="enum"),
        ),
        shop,
    )
    by_id: dict[str, list[Finding]] = {}
    for f in report.errors:
        by_id.setdefault(f.interaction_id, []).append(f)
    assert [f.path for f in by_id["cat-barks"]] == ["$.body.barks"]
    assert by_id["fish"][0].rule == "discriminator" and by_id["fish"][0].path == "$.body.petType"
    assert "'doggo'" in by_id["fish"][0].message and "Cat" in by_id["fish"][0].message
    assert [f.path for f in by_id["lion-stripes"]] == ["$.body.stripes"]
    assert [f.path for f in by_id["enum"]] == ["$.body.livesLeft"]  # the dog variant does not have livesLeft


def test_discriminator_const_pinned_inline_variants_31() -> None:
    spec = mini({
        "oneOf": [
            {"type": "object", "required": ["type", "radius"],
             "properties": {"type": {"const": "circle"}, "radius": {"type": "number"}}},
            {"type": "object", "required": ["type", "side"],
             "properties": {"type": {"type": "string", "enum": ["square"]}, "side": {"type": "number"}}},
        ],
        "discriminator": {"propertyName": "type"},
    }, version="3.1.0")
    ok = check_compatibility(contract(get("/thing", {"type": "square", "side": 2.5})), spec)
    assert ok.compatible, ok.to_text()
    bad = check_compatibility(contract(get("/thing", {"type": "circle", "side": 2})), spec)
    assert ("$.body.side", "undocumented-field") in findings(bad, "error")


def test_one_of_without_discriminator() -> None:
    spec = mini({}, components={
        "A": {"type": "object", "required": ["a"], "properties": {"a": {"type": "string"}}},
        "B": {"type": "object", "required": ["b"], "properties": {"b": {"type": "integer"}}},
    })
    spec["paths"]["/thing"]["get"]["responses"]["200"]["content"]["application/json"]["schema"] = {
        "anyOf": [{"$ref": "#/components/schemas/A"}, {"$ref": "#/components/schemas/B"}]
    }
    some = check_compatibility(contract(get("/thing", {"a": "x"})), spec)
    assert some.compatible and findings(some, "warning") == [("$.body", "variant")]
    assert "['B']" in some.warnings[0].message
    none = check_compatibility(contract(get("/thing", {"c": "x"})), spec)
    assert ("$.body", "variant") in findings(none, "error")
    # a request matching one variant needs no warning
    spec["paths"]["/thing"]["post"] = {
        "requestBody": {"content": {"application/json": {"schema": {"oneOf": [{"$ref": "#/components/schemas/A"},
                                                                            {"$ref": "#/components/schemas/B"}]}}}},
        "responses": {"204": {"description": "done"}},
    }
    assert check_compatibility(contract(post("/thing", {"a": "x"}, status=204)), spec).findings == []


def test_all_of_merging_and_all_of_polymorphism() -> None:
    components = {
        "Base": {"type": "object", "required": ["kind", "id"], "properties": {"kind": {"type": "string"}, "id": {"type": "integer"}},
                 "discriminator": {"propertyName": "kind", "mapping": {"ext": "#/components/schemas/Ext"}}},
        "Ext": {"allOf": [{"$ref": "#/components/schemas/Base"},
                          {"type": "object", "required": ["more"], "properties": {"more": {"type": "boolean"},
                                                                                    "id": {"minimum": 1}}}]},
    }
    spec = mini({"$ref": "#/components/schemas/Base"}, components=components)
    ok = check_compatibility(contract(get("/thing", {"kind": "ext", "id": 1, "more": True})), spec)
    assert ok.compatible, ok.to_text()
    merged = mini({"$ref": "#/components/schemas/Ext"}, components=components)
    report = check_compatibility(contract(get("/thing", {"kind": "ext", "id": {"$type": "integer", "$example": 0}})), merged)
    assert [f.path for f in report.errors] == ["$.body.id"]  # allOf merged minimum: 1


def test_nullable_one_of_and_recursive_tree(shop: OpenAPI) -> None:
    spec = mini({"type": "object", "required": ["pet"], "properties": {
        "pet": {"oneOf": [{"$ref": "#/components/schemas/A"}, {"type": "null"}]}}},
        components={"A": {"type": "object", "required": ["a"], "properties": {"a": {"type": "string"}}}}, version="3.1.0")
    report = check_compatibility(contract(get("/thing", {"pet": {"a": "x"}})), spec)
    assert findings(report, "error") == [("$.body.pet", "nullable")]
    assert check_compatibility(contract(get("/thing", {"pet": {"$fields": {"a": "x"}, "$nullable": True}})), spec).compatible
    tree = {"name": "root", "children": {"$optional": True, "$eachLike": {
        "name": "leaf", "children": {"$optional": True, "$eachLike": {"name": "x", "colour": "red"}}}}}
    deep = check_compatibility(contract(get("/tree", tree)), shop)
    assert [f.path for f in deep.errors] == ["$.body.children[*].children[*].colour"]


# ---------------------------------------------------------------------------
# Report formats and robustness
# ---------------------------------------------------------------------------


def test_report_formats(shop: OpenAPI) -> None:
    report = check_compatibility(
        contract(get("/products/10", {"colour": "red"}), messages=[{"id": "evt", "payload": {"a": 1}}]), shop
    )
    data = report.to_dict()
    assert data["compatible"] is False and data["errors"] == 1 and data["skipped"]
    json.dumps(data)
    text = report.to_text()
    assert "INCOMPATIBLE" in text and "$.body.colour" in text and "SKIPPED message 'evt'" in text
    assert "| error | `it` | response.body | `$.body.colour` |" in report.to_markdown()
    xml = report.to_junit_xml()
    assert 'failures="1"' in xml and "$.body.colour" in xml
    clean = check_compatibility(contract(get("/products/10", {"id": 1})), shop)
    assert "No problems found." in clean.to_markdown() and 'failures="0"' in clean.to_junit_xml()
    assert str(report.findings[0]).startswith("ERROR it [response.body]")
    assert report.findings[0].to_dict()["rule"] == "undocumented-field"


def test_broken_reference_becomes_a_finding_not_a_crash() -> None:
    spec = mini({"$ref": "#/components/schemas/Missing"})
    report = check_compatibility(contract(get("/thing", {"a": 1})), spec)
    assert not report.compatible and report.errors[0].rule == "spec-error"
    assert "does not point" in report.errors[0].message


def test_odd_specs_do_not_crash() -> None:
    spec = {"openapi": "3.0.0", "info": {"title": "odd"}, "paths": {
        "/a": {"get": {"responses": {"200": {"description": "no content"}}}, "parameters": ["junk"]},
        "/b": "not a path item",
        "/c": {"get": {"responses": None}},
        "/d": {"get": {"responses": {"200": {"content": {"application/json": {}}}}}},
        "/e": {"get": {"responses": {"200": {"content": {"application/json": {"schema": {
            "type": "object", "required": ["x"], "properties": {"x": {"type": "string", "pattern": "("}}}}}}}}},
    }}
    report = check_compatibility(
        contract(get("/a", {"x": 1}, iid="a"), get("/c", iid="c"), get("/d", {"x": 1}, iid="d"), get("/e", {"x": "y"}, iid="e")),
        spec,
    )
    by_id = {f.interaction_id: f.rule for f in report.findings}
    assert by_id["a"] == "undocumented-body" and by_id["c"] == "undocumented-status"
    assert "d" not in by_id  # no schema: nothing to compare
    assert by_id.get("e") == "schema"  # invalid pattern reported, not raised


# ---------------------------------------------------------------------------
# Drift
# ---------------------------------------------------------------------------


def provider_app(variant: str) -> Starlette:
    products = {10: {"id": 10, "name": "Lamp", "price": 9.5, "currency": "EUR", "sku": "ABC-123"}}

    async def list_products(request: Request) -> Response:
        if variant == "text":
            return PlainTextResponse("hello")
        if variant == "broken-json":
            return Response(b"{not json", media_type="application/json")
        if variant == "empty":
            return Response(b"", media_type="application/json")
        if variant == "xml":
            return Response(b"<a/>", media_type="application/xml")
        return JSONResponse(list(products.values()))

    async def get_product(request: Request) -> Response:
        if variant == "v2":
            return JSONResponse({"id": 10, "name": "Lamp", "unit_price": 9.5, "currency": "JPY"})
        if variant == "500":
            return JSONResponse({"error": "boom"}, status_code=500)
        return JSONResponse(products[int(request.path_params["id"])])

    async def search(request: Request) -> Response:
        return JSONResponse([])

    async def create(request: Request) -> Response:
        body = await request.json()
        return JSONResponse({"id": 11, **body}, status_code=201)

    async def tree(request: Request) -> Response:
        return JSONResponse({"name": "a", "children": [{"name": "b", "extra": True}]})

    async def nothing(request: Request) -> Response:
        return JSONResponse({"ok": True})

    async def gone(request: Request) -> Response:
        return Response(status_code=204)

    return Starlette(routes=[
        Route("/products", list_products, methods=["GET"]),
        Route("/products", create, methods=["POST"]),
        Route("/products/search", search, methods=["GET"]),
        Route("/products/{id:int}", get_product, methods=["GET"]),
        Route("/tree", tree, methods=["GET"]),
        Route("/pets/{id}", nothing, methods=["GET"]),
        Route("/animals/{id}", nothing, methods=["GET"]),
        Route("/plain", nothing, methods=["GET"]),
        Route("/plain", gone, methods=["DELETE"]),
    ])


def drift_spec(shop: OpenAPI) -> dict[str, Any]:
    spec = copy.deepcopy(shop.spec)
    spec["paths"]["/products/search"]["get"]["parameters"][0]["example"] = "lamp"
    for path in ("/pets/{id}", "/animals/{id}"):
        spec["paths"][path]["get"]["parameters"][0]["example"] = "1"
    return spec


def test_drift_none_for_a_matching_provider(shop: OpenAPI) -> None:
    spec = drift_spec(shop)
    for path in ("/pets/{id}", "/animals/{id}"):
        del spec["paths"][path]
    with BackgroundServer(provider_app("v1")) as server:
        report = drift_check(spec, server.url)
    warnings = [f for f in report.findings if f.severity == "warning"]
    assert report.ok, report.to_text()
    assert report.checked == 4
    assert [w.details for w in warnings] == [["$.children[*].extra"]]
    assert any("POST /products: not called" in s for s in report.skipped)
    assert "NO DRIFT" in report.to_text()


def test_drift_found_for_a_changed_provider(shop: OpenAPI) -> None:
    with BackgroundServer(provider_app("v2")) as server:
        report = drift_check(drift_spec(shop), server.url, headers={"X-Test": "1"})
    assert not report.ok
    finding = next(f for f in report.findings if f.path == "/products/{id}" and f.severity == "error")
    assert finding.status == 200 and finding.url.endswith("/products/10")
    assert any("'price' is a required property" in d for d in finding.details)
    assert any("$.currency" in d and "JPY" in d for d in finding.details)
    extra = next(f for f in report.findings if f.path == "/products/{id}" and f.severity == "warning")
    assert extra.details == ["$.unit_price"]
    # the pets/animals stubs return {"ok": true}, which matches no variant
    assert any(f.path == "/pets/{id}" and f.severity == "error" for f in report.findings)
    assert "DRIFT FOUND" in report.to_text() and "| error |" in report.to_markdown()
    xml = report.to_junit_xml()
    assert "GET /products/{id}" in xml and "<skipped" in xml
    assert json.loads(json.dumps(report.to_dict()))["ok"] is False


@pytest.mark.parametrize(
    ("variant", "message"),
    [
        ("text", "content type text/plain"),
        ("broken-json", "not valid JSON"),
        ("empty", "body is empty"),
        ("xml", "content type application/xml"),
    ],
)
def test_drift_body_problems(shop: OpenAPI, variant: str, message: str) -> None:
    with BackgroundServer(provider_app(variant)) as server:
        report = drift_check(drift_spec(shop), server.url)
    finding = next(f for f in report.findings if f.path == "/products")
    assert finding.severity == "error" and message in finding.message


def test_drift_undocumented_status_and_unreachable(shop: OpenAPI) -> None:
    with BackgroundServer(provider_app("500")) as server:
        report = drift_check(drift_spec(shop), server.url)
    finding = next(f for f in report.findings if f.path == "/products/{id}")
    assert "status 500 is not documented" in finding.message and finding.details
    down = drift_check(drift_spec(shop), f"http://127.0.0.1:{free_port()}", timeout=2)
    assert not down.ok and all("not reachable" in f.message for f in down.findings)


def test_drift_skips_and_unsafe_calls(shop: OpenAPI) -> None:
    spec = copy.deepcopy(shop.spec)  # /products/search has a required q without example
    spec["paths"]["/products"]["post"]["requestBody"]["content"]["application/json"]["example"] = {
        "name": "Desk", "price": 5, "currency": "EUR"}
    spec["paths"]["/products"]["post"]["responses"]["201"]["content"]["application/json"]["schema"] = {
        "type": "object", "required": ["id"], "properties": {"id": {"type": "integer"}}}
    spec["paths"]["/plain"] = {"get": {"responses": {"200": {"description": "no content"}}},
                               "delete": {"responses": {"204": {"description": "gone"}}}}
    with BackgroundServer(provider_app("v1")) as server:
        report = drift_check(spec, server.url, include_unsafe=True)
    assert any(s.startswith("GET /products/search: required query parameter 'q'") for s in report.skipped)
    assert "POST /products" in report.operations
    post_findings = [f for f in report.findings if f.method == "POST"]
    assert post_findings and post_findings[0].severity == "warning"  # undocumented fields echoed back
    plain = [f for f in report.findings if f.path == "/plain"]
    assert any("documents no content" in f.message for f in plain)


def test_drift_request_body_from_schema_and_media_examples(shop: OpenAPI) -> None:
    spec = copy.deepcopy(shop.spec)
    spec["paths"] = {"/products": spec["paths"]["/products"]}
    spec["paths"]["/products"]["get"]["parameters"] = [
        {"name": "limit", "in": "query", "required": True, "examples": {"one": {"value": 1}}},
        {"name": "X-Flag", "in": "header", "required": True, "schema": {"type": "boolean", "default": True}},
    ]
    with BackgroundServer(provider_app("v1")) as server:
        report = drift_check(spec, server.url, include_unsafe=True)
    assert report.checked == 2 and report.ok, report.to_text()


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------


def test_contract_from_openapi_is_lint_clean_and_compatible(shop: OpenAPI) -> None:
    generated = contract_from_openapi(SHOP, "web", "shop")
    assert generated.lint() == []
    ids = [i.id for i in generated.interactions]
    assert ids == ["list-products", "create-product", "get-product", "search-products", "get-pet", "get-animal", "get-tree"]
    report = check_compatibility(generated, shop)
    assert report.compatible, report.to_text()
    product = generated.interaction("get-product")
    assert product.request.path == {"$regex": r"^/products/-?\d+$", "$example": "/products/10"}
    assert product.request.headers == {"Accept": "application/json"}
    assert product.response.headers == {"Content-Type": "application/json"}
    assert match(product.response.body, {"id": 1, "name": "x", "price": 2.0, "currency": "EUR"}) == []
    search = generated.interaction("search-products")
    assert search.request.query == {"q": {"$type": "string", "$example": "example"}}
    pet = generated.interaction("get-pet").response.body
    assert [v["$fields"]["petType"] for v in pet["$oneOf"]] == [{"$equals": "cat"}, {"$equals": "doggo"}]
    assert generated.metadata["openapi_title"] == "Shop API"
    create = generated.interaction("create-product").request.body
    assert "id" not in create["$fields"] and create["$strict"] is True  # readOnly dropped, closed object
    assert example_of(create)["price"] == 1  # exclusiveMinimum 0 -> valid example


def test_contract_from_openapi_filters_operations(shop: OpenAPI) -> None:
    only = contract_from_openapi(shop, "web", "shop", operation_ids=["getProduct", "getTree"])
    assert [i.id for i in only.interactions] == ["get-product", "get-tree"]
    with pytest.raises(OpenAPIError, match="unknown operationId.*nope"):
        contract_from_openapi(shop, "web", "shop", operation_ids=["nope"])


def test_contract_from_openapi_odd_operations() -> None:
    spec = {"openapi": "3.0.0", "info": {"title": "odd", "version": "2"}, "paths": {
        "/x/{uid}": {"get": {"parameters": [
            {"name": "uid", "in": "path", "required": True, "schema": {"type": "string", "format": "uuid"}},
            {"name": "mode", "in": "query", "required": True, "schema": {"type": "string", "enum": ["a", "b"]}},
            {"name": "n", "in": "query", "required": True, "schema": {"type": "integer"}},
        ], "responses": {"2XX": {"description": "ok"}}},
            "put": {"responses": {"404": {"description": "x"}}},
            "delete": {"responses": {}}},
        "/y/{slug}": {"get": {"description": "  ", "responses": {"default": {"description": "x"}}}},
    }}
    generated = contract_from_openapi(spec, "a", "b")
    first = generated.interactions[0]
    assert first.request.path["$example"] == "/x/3fa85f64-5717-4562-b3fc-2c963f66afa6"
    assert first.request.query["mode"] == {"$enum": ["a", "b"], "$example": "a"}
    assert first.request.query["n"] == {"$regex": r"^-?\d+$", "$example": "1"}
    assert first.response.status == 200
    assert [i.response.status for i in generated.interactions[1:]] == [404, 200, 200]
    assert generated.interactions[-1].request.path["$example"] == "/y/example"
    assert generated.lint() == []


def test_schema_to_spec_mappings(shop: OpenAPI) -> None:
    assert schema_to_spec({"type": "string", "pattern": "[a-z]+", "maxLength": 5}, shop) == {
        "$type": "string", "$regex": "(?s).*(?:[a-z]+).*", "$maxLength": 5}
    assert schema_to_spec({"type": "string", "pattern": "^ab"}, shop)["$regex"] == "(?s)(?:ab).*"
    assert schema_to_spec({"type": "integer", "exclusiveMinimum": 0, "maximum": 9, "example": 3}, OpenAPI(mini({}, version="3.1.0"))) == {
        "$type": "integer", "$min": 1, "$max": 9, "$example": 3}
    assert schema_to_spec({"type": "string", "enum": ["a", None], "nullable": True}, shop) == {
        "$enum": ["a"], "$nullable": True}
    assert schema_to_spec({"const": 5}, shop) == {"$equals": 5}
    assert schema_to_spec({"type": ["string", "integer"]}, OpenAPI(mini({}, version="3.1.0"))) == {
        "$oneOf": [{"$type": "integer"}, {"$type": "string"}]}
    assert schema_to_spec({"type": "object"}, shop) == {"$type": "object"}
    assert schema_to_spec({}, shop) == {"$type": "any"}
    assert schema_to_spec({"type": "boolean", "default": False}, shop) == {"$type": "boolean", "$example": False}
    assert schema_to_spec({"type": "string", "format": "uuid", "example": "nope"}, shop) == {
        "$type": "string", "$format": "uuid"}  # invalid example dropped
    assert schema_to_spec({"type": "object", "properties": {"$id": {"type": "string"}}, "required": ["$id"]}, shop) == {
        "$fields": {"$id": {"$type": "string"}}}
    assert schema_to_spec({"type": "array", "items": {"type": "null"}, "minItems": 2, "maxItems": 3}, shop) == {
        "$eachLike": {"$type": "null"}, "$minItems": 2, "$maxItems": 3}
    secret = {"type": "object", "properties": {"pw": {"type": "string", "writeOnly": True}, "id": {"type": "integer", "readOnly": True}}}
    assert list(schema_to_spec(secret, shop)) == ["id"]
    assert list(schema_to_spec(secret, shop, direction="request")) == ["pw"]
    tree = schema_to_spec({"$ref": "#/components/schemas/Node"}, shop)
    assert tree["children"]["$eachLike"] == {"$type": "any", "$description": "recursive reference to Node"}
    nullable_obj = schema_to_spec({"type": "object", "nullable": True, "properties": {"a": {"type": "string"}}}, shop)
    assert nullable_obj == {"$fields": {"a": {"$type": "string", "$optional": True}}, "$nullable": True}
    animal = schema_to_spec({"oneOf": [{"$ref": "#/components/schemas/Lion"}, {"$ref": "#/components/schemas/Tiger"}],
                             "discriminator": {"propertyName": "kind"}, "nullable": True}, shop)
    assert animal["$nullable"] is True
    assert [v["$fields"]["kind"] for v in animal["$oneOf"]] == [{"$equals": "Lion"}, {"$equals": "Tiger"}]


# ---------------------------------------------------------------------------
# Regression and fail-safe behaviour
# ---------------------------------------------------------------------------

DEMO = Path(__file__).resolve().parents[1] / "examples" / "demo"


@pytest.mark.skipif(not (DEMO / "openapi" / "product-service.v2.yaml").exists(), reason="demo files not present")
def test_demo_contract_regression_consumer_reads_a_subset() -> None:
    """The consumer lists only the fields it reads: provider-required fields it ignores are not errors."""
    contract = Contract.load(DEMO / "contracts" / "web-shop--product-service.yaml")
    v1 = check_compatibility(contract, load_spec(DEMO / "openapi" / "product-service.v1.yaml"))
    assert v1.compatible, v1.to_text()
    assert not [f for f in v1.findings if "is a required property" in f.message]
    v2 = check_compatibility(contract, load_spec(DEMO / "openapi" / "product-service.v2.yaml"))
    errors = [(f.location, f.path, f.message) for f in v2.errors]
    assert any(path.endswith(".price") and loc == "response.body" for loc, path, _ in errors)
    assert any("JPY" in message for _, _, message in errors)
    assert any(loc == "request.body" and path == "$.body.unit_price" for loc, path, _ in errors)


def test_malformed_schema_keywords_are_dropped_not_trusted() -> None:
    spec = mini({"type": "object", "required": "name", "properties": {"name": {"type": 5}, "tags": {"type": "array", "items": "x"},
                                                                     "n": {"type": "integer", "minimum": "zero"}},
                 "discriminator": {"propertyName": 3}, "allOf": "x", "oneOf": [1, None]})
    api = OpenAPI(spec)
    converted = api.json_schema(api.response_schema(api.find_operation("GET", "/thing"), 200))
    assert "required" not in converted and converted["properties"]["name"] == {}
    assert converted["properties"]["tags"] == {"type": "array"}
    assert converted["properties"]["n"] == {"type": "integer"} and "discriminator" not in converted
    report = check_compatibility(contract(get("/thing", {"name": "x", "n": {"$type": "integer", "$example": 1}})), spec)
    assert all(f.rule != "internal-error" for f in report.findings)
    assert contract_from_openapi(spec, "a", "b").interactions
    weird_params = mini({"type": "string"})
    weird_params["paths"]["/thing"]["get"]["parameters"] = [{"in": "query"}, {"name": 5, "in": "query"}, "junk"]
    weird_params["paths"]["/thing"]["get"]["operationId"] = ["not", "a", "string"]
    weird_params["servers"] = "nope"
    api = OpenAPI(weird_params)
    assert api.operations()[0].parameters == [] and api.operations()[0].operation_id is None


def test_unexpected_errors_fail_closed(monkeypatch: pytest.MonkeyPatch, shop: OpenAPI) -> None:
    import contractsentinel.openapi as module

    def explode(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("kaboom")

    monkeypatch.setattr(module._InteractionChecker, "run", explode)
    report = check_compatibility(contract(get("/products/1", {"id": 1})), shop)
    assert not report.compatible and report.errors[0].rule == "internal-error" and "kaboom" in report.errors[0].message
    monkeypatch.undo()

    monkeypatch.setattr(module, "_interaction_for", lambda api, op, iid: explode() if op.operation_id == "getTree" else
                        Interaction(iid, iid, module.HttpRequest("GET", "/x"), module.HttpResponse(200)))
    generated = contract_from_openapi(shop, "a", "b")
    assert "get-tree" not in [i.id for i in generated.interactions]
    assert generated.metadata["skipped_operations"] == ["GET /tree: RuntimeError: kaboom"]
    monkeypatch.undo()

    monkeypatch.setattr(module._SpecBuilder, "build", lambda *a, **k: (_ for _ in ()).throw(RecursionError()))
    with pytest.raises(OpenAPIError, match="nested too deeply"):
        schema_to_spec({"type": "object"}, shop)
    monkeypatch.undo()

    spec = drift_spec(shop)
    monkeypatch.setattr(module, "_check_drift_response", explode)
    original_prepare = module._prepare_call
    monkeypatch.setattr(module, "_prepare_call", lambda api, op: explode() if op.path_template == "/tree" else original_prepare(api, op))
    with BackgroundServer(provider_app("v1")) as server:
        drift = drift_check(spec, server.url)
    assert not drift.ok and all("could not check the response (RuntimeError: kaboom)" in f.message for f in drift.findings)
    assert any(s.startswith("GET /tree: cannot build a request (RuntimeError") for s in drift.skipped)


def test_deeply_recursive_all_of_does_not_crash() -> None:
    components = {"A": {"allOf": [{"$ref": "#/components/schemas/B"}], "properties": {"a": {"$ref": "#/components/schemas/A"}}},
                  "B": {"allOf": [{"$ref": "#/components/schemas/A"}], "oneOf": [{"$ref": "#/components/schemas/A"}]}}
    spec = mini({"$ref": "#/components/schemas/A"}, components=components)
    report = check_compatibility(contract(get("/thing", {"a": {"a": {"a": 1}}})), spec)
    assert report.checked == 1
    assert contract_from_openapi(spec, "x", "y").interactions
