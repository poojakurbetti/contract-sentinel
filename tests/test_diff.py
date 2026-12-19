"""Tests for contractsentinel.diff: breaking-change classification and consumer impact."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from contractsentinel.contract import Contract
from contractsentinel.diff import Change, DiffReport, analyse, diff_specs
from contractsentinel.openapi import OpenAPI, OpenAPIError

SHOP = Path(__file__).parent / "fixtures" / "platform" / "shop.v1.yaml"


@pytest.fixture()
def v1() -> dict[str, Any]:
    return yaml.safe_load(SHOP.read_text())


def schemas(spec: dict[str, Any]) -> dict[str, Any]:
    return spec["components"]["schemas"]


def categories(changes: list[Change], severity: str | None = None) -> set[tuple[str, str]]:
    return {(c.category, c.field) for c in changes if severity is None or c.severity == severity}


def only(changes: list[Change], category: str) -> Change:
    found = [c for c in changes if c.category == category]
    assert found, f"no {category} in {[c.category for c in changes]}"
    return found[0]


def web(*interactions: dict[str, Any]) -> Contract:
    return Contract.from_dict({"consumer": "web", "provider": "shop", "interactions": list(interactions)})


def interaction(iid: str, method: str, path: str, *, status: int = 200, body: Any = None, request_body: Any = None,
                query: dict[str, Any] | None = None, headers: dict[str, Any] | None = None) -> dict[str, Any]:
    request: dict[str, Any] = {"method": method, "path": path}
    if request_body is not None:
        request["body"] = request_body
    if query:
        request["query"] = query
    if headers:
        request["headers"] = headers
    response: dict[str, Any] = {"status": status}
    if body is not None:
        response["body"] = body
    return {"id": iid, "request": request, "response": response}


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def test_identical_specs_have_no_changes(v1: dict[str, Any]) -> None:
    assert diff_specs(v1, copy.deepcopy(v1)) == []
    report = analyse(v1, copy.deepcopy(v1))
    assert report.ok and report.changes == [] and "OK" in report.to_text()


def test_operation_level_changes(v1: dict[str, Any]) -> None:
    v2 = copy.deepcopy(v1)
    del v2["paths"]["/tree"]
    del v2["paths"]["/products"]["post"]
    del v2["paths"]["/products/{id}"]["get"]["responses"]["200"]
    del v2["paths"]["/products/{id}"]["get"]["responses"]["404"]
    v2["paths"]["/products/{id}"]["get"]["responses"]["410"] = {"description": "gone"}
    v2["paths"]["/new"] = {"get": {"responses": {"200": {"description": "ok"}}}}
    changes = diff_specs(v1, v2)
    breaking = categories(changes, "breaking")
    assert ("path-removed", "") in breaking
    assert ("operation-removed", "") in breaking
    assert ("response-removed", "") in breaking
    non_breaking = categories(changes, "non-breaking")
    assert ("operation-added", "") in non_breaking and ("response-added", "") in non_breaking
    removed_404 = [c for c in changes if c.category == "response-removed" and c.location == "response.404"]
    assert removed_404 and removed_404[0].severity == "non-breaking"
    assert only(changes, "path-removed").message == "path /tree was removed (GET)"
    assert only(changes, "operation-removed").message == "operation POST /products was removed"


def test_parameter_changes(v1: dict[str, Any]) -> None:
    v2 = copy.deepcopy(v1)
    params = v2["paths"]["/products"]["get"]["parameters"]
    params[0]["required"] = True  # category became required
    params[0]["schema"]["enum"] = ["lamps"]  # desks removed
    params[1]["schema"] = {"type": "string"}  # limit: integer -> string widens (fine)
    params.append({"name": "region", "in": "query", "required": True, "schema": {"type": "string"}})
    params.append({"name": "debug", "in": "query", "schema": {"type": "boolean"}})
    v2["paths"]["/products/search"]["get"]["parameters"][0]["schema"] = {"type": "integer"}  # string -> integer
    v2["paths"]["/products/{id}"]["parameters"][0]["name"] = "productId"  # renamed path param: no change
    v2["paths"]["/products/{productId}"] = v2["paths"].pop("/products/{id}")
    v2["paths"]["/pets/{id}"]["get"]["parameters"].append({"name": "kind", "in": "query", "schema": {"type": "string", "enum": ["a"]}})
    v1_pets = v1["paths"]["/pets/{id}"]["get"]["parameters"]
    v1_pets.append({"name": "kind", "in": "query", "schema": {"type": "string"}})
    changes = diff_specs(v1, v2)
    breaking = categories(changes, "breaking")
    assert breaking == {
        ("parameter-became-required", "category"),
        ("parameter-enum-value-removed", "category"),
        ("parameter-required-added", "region"),
        ("parameter-type-changed", "q"),
        ("parameter-enum-added", "kind"),
    }
    assert ("parameter-added", "debug") in categories(changes, "non-breaking")
    assert not [c for c in changes if "/products/{" in c.path]


def test_parameter_removed_is_not_breaking(v1: dict[str, Any]) -> None:
    v2 = copy.deepcopy(v1)
    v2["paths"]["/products"]["get"]["parameters"] = []
    assert categories(diff_specs(v1, v2)) == {("parameter-removed", "category"), ("parameter-removed", "limit")}


def test_response_body_changes(v1: dict[str, Any]) -> None:
    v2 = copy.deepcopy(v1)
    product = schemas(v2)["Product"]
    product["properties"]["unit_price"] = product["properties"].pop("price")
    product["required"] = ["id", "unit_price", "currency"]  # name no longer required
    product["properties"]["currency"]["enum"] = ["EUR", "USD", "JPY"]
    product["properties"]["discount"] = {"type": "string", "nullable": True}  # number -> string
    product["properties"]["tags"]["items"] = {"type": "integer"}  # array items change
    product["properties"]["id"]["nullable"] = True
    product["properties"]["sku"].pop("pattern")
    changes = [c for c in diff_specs(v1, v2) if c.path == "/products/{id}" and c.location == "response.200.body"]
    breaking = categories(changes, "breaking")
    assert breaking == {
        ("response-property-removed", "$.price"),
        ("response-property-optional", "$.name"),
        ("response-enum-value-added", "$.currency"),
        ("response-type-changed", "$.discount"),
        ("response-type-changed", "$.tags[*]"),
        ("response-became-nullable", "$.id"),
        ("response-constraint-loosened", "$.sku"),  # pattern removed: values outside it can now appear
    }
    assert ("response-property-added", "$.unit_price") in categories(changes, "non-breaking")
    enum = only(changes, "response-enum-value-added")
    assert '["JPY"]' in enum.message and enum.method == "GET" and enum.location == "response.200.body"
    assert "GET /products/{id} response 200 body" in only(changes, "response-property-removed").message


def test_response_compatible_changes(v1: dict[str, Any]) -> None:
    v2 = copy.deepcopy(v1)
    product = schemas(v2)["Product"]
    product["properties"]["currency"]["enum"] = ["EUR"]  # fewer values
    product["properties"]["discount"] = {"type": "integer"}  # number -> integer, no longer nullable
    product["properties"]["name"]["enum"] = ["a", "b"]  # newly restricted
    product["properties"]["extra"] = {"type": "string"}
    product["required"].append("extra")
    changes = [c for c in diff_specs(v1, v2) if c.path == "/products/{id}"]
    assert all(c.severity == "non-breaking" for c in changes), [str(c) for c in changes if c.breaking]
    assert {c.category for c in changes} >= {
        "response-enum-value-removed", "response-type-changed", "nullable-changed", "response-enum-added", "response-property-added"}


def test_response_enum_dropped_and_media_type_removed(v1: dict[str, Any]) -> None:
    v2 = copy.deepcopy(v1)
    schemas(v2)["Product"]["properties"]["currency"].pop("enum")
    v2["paths"]["/tree"]["get"]["responses"]["200"]["content"] = {"text/plain": {"schema": {"type": "string"}}}
    changes = diff_specs(v1, v2)
    assert ("response-enum-removed", "$.currency") in categories(changes, "breaking")
    media = only(changes, "response-media-type-removed")
    assert media.breaking and media.location == "response.200" and "application/json" in media.message


def test_request_body_changes(v1: dict[str, Any]) -> None:
    v2 = copy.deepcopy(v1)
    new = schemas(v2)["NewProduct"]
    new["required"].append("tags")  # existing optional became required
    new["properties"]["sku"] = {"type": "string"}
    new["required"].append("sku")  # new required property
    new["properties"]["currency"]["enum"] = ["EUR"]  # USD removed
    new["properties"]["price"] = {"type": "integer"}  # number -> integer narrows
    new["properties"]["name"] = {"type": "string", "nullable": True}
    new["properties"]["note"] = {"type": "string"}
    changes = diff_specs(v1, v2)
    breaking = categories([c for c in changes if c.location == "request.body"], "breaking")
    assert breaking == {
        ("request-property-became-required", "$.tags"),
        ("request-property-required-added", "$.sku"),
        ("request-enum-value-removed", "$.currency"),
        ("request-type-changed", "$.price"),
    }
    non_breaking = categories([c for c in changes if c.location == "request.body"], "non-breaking")
    assert ("request-property-added", "$.note") in non_breaking and ("nullable-changed", "$.name") in non_breaking


def test_request_widening_nullable_and_closed_objects(v1: dict[str, Any]) -> None:
    v1 = copy.deepcopy(v1)
    old = schemas(v1)["NewProduct"]
    old.pop("additionalProperties")
    old["properties"]["count"] = {"type": "integer"}
    old["properties"]["note"] = {"type": "string", "nullable": True}
    old["properties"]["mode"] = {"type": "string"}
    v2 = copy.deepcopy(v1)
    new = schemas(v2)["NewProduct"]
    new["properties"]["count"] = {"type": "number"}  # integer -> number widens: fine
    new["properties"]["note"] = {"type": "string"}  # no longer nullable
    new["properties"]["mode"] = {"type": "string", "enum": ["a"]}  # newly restricted
    new["properties"]["currency"]["enum"].append("JPY")  # accepts more: fine
    new["properties"].pop("tags")
    new["additionalProperties"] = False
    changes = [c for c in diff_specs(v1, v2) if c.location == "request.body"]
    breaking = categories(changes, "breaking")
    assert breaking == {
        ("request-no-longer-nullable", "$.note"),
        ("request-enum-added", "$.mode"),
        ("request-property-removed", "$.tags"),
        ("request-additional-properties-restricted", "$"),
    }
    assert ("request-type-changed", "$.count") in categories(changes, "non-breaking")
    assert ("request-enum-value-added", "$.currency") in categories(changes, "non-breaking")
    open_removal = copy.deepcopy(v1)
    schemas(open_removal)["NewProduct"]["properties"].pop("tags")
    assert categories(diff_specs(v1, open_removal)) == {("request-property-removed", "$.tags")}
    assert not diff_specs(v1, open_removal)[0].breaking


def test_request_body_presence_and_media(v1: dict[str, Any]) -> None:
    v2 = copy.deepcopy(v1)
    v2["paths"]["/products/search"]["get"]["requestBody"] = {"required": True, "content": {"application/json": {"schema": {"type": "object"}}}}
    v2["paths"]["/tree"]["get"]["requestBody"] = {"content": {"application/json": {"schema": {"type": "object"}}}}
    v2["paths"]["/products"]["post"]["requestBody"]["content"] = {"text/csv": {"schema": {"type": "string"}}}
    changes = diff_specs(v1, v2)
    added = [c for c in changes if c.category == "request-body-added"]
    assert {(c.path, c.severity) for c in added} == {("/products/search", "breaking"), ("/tree", "non-breaking")}
    assert only(changes, "request-media-type-removed").breaking
    v3 = copy.deepcopy(v2)
    v3["paths"]["/tree"]["get"]["requestBody"]["required"] = True
    assert only(diff_specs(v2, v3), "request-body-became-required").breaking
    v4 = copy.deepcopy(v1)
    del v4["paths"]["/products"]["post"]["requestBody"]
    assert not only(diff_specs(v1, v4), "request-body-removed").breaking


def test_variants_and_recursion(v1: dict[str, Any]) -> None:
    v2 = copy.deepcopy(v1)
    schemas(v2)["Bird"] = {"type": "object", "required": ["petType", "name"], "properties": {"petType": {"type": "string"}, "name": {"type": "string"}}}
    schemas(v2)["Pet"]["oneOf"].append({"$ref": "#/components/schemas/Bird"})
    schemas(v2)["Cat"]["allOf"][1]["properties"]["livesLeft"] = {"type": "string"}
    schemas(v2)["Node"]["properties"]["children"]["items"]["properties"] = {"name": {"type": "integer"}}
    changes = diff_specs(v1, v2)
    assert ("response-variant-added", "$") in categories(changes, "breaking")
    assert ("response-type-changed", "$.livesLeft") in categories(changes, "breaking")
    tree = [c for c in changes if c.path == "/tree"]
    assert tree and all(c.field.startswith("$.children[*]") for c in tree)
    request_variants = copy.deepcopy(v1)
    request_variants["paths"]["/products"]["post"]["requestBody"]["content"]["application/json"]["schema"] = {
        "oneOf": [{"$ref": "#/components/schemas/NewProduct"}, {"$ref": "#/components/schemas/Error"}]}
    narrowed = copy.deepcopy(request_variants)
    narrowed["paths"]["/products"]["post"]["requestBody"]["content"]["application/json"]["schema"]["oneOf"].pop()
    assert ("request-variant-removed", "$") in categories(diff_specs(request_variants, narrowed), "breaking")
    assert not only(diff_specs(narrowed, request_variants), "request-variant-added").breaking
    assert not only(diff_specs(v2, v1), "response-variant-removed").breaking


def test_bad_input_is_a_clear_error(v1: dict[str, Any]) -> None:
    with pytest.raises(OpenAPIError, match="Swagger"):
        diff_specs({"swagger": "2.0"}, v1)
    odd = {"openapi": "3.0.0", "paths": {"/a": {"get": {"responses": {"200": {"content": {"application/json": {}}}}}}}}
    odd2 = copy.deepcopy(odd)
    odd2["paths"]["/a"]["get"]["responses"]["200"]["content"] = {"text/html": {}}
    assert categories(diff_specs(odd, odd2)) == {("response-media-type-removed", "")}
    assert diff_specs(odd, OpenAPI(copy.deepcopy(odd))) == []


# ---------------------------------------------------------------------------
# Consumer impact
# ---------------------------------------------------------------------------


@pytest.fixture()
def v2(v1: dict[str, Any]) -> dict[str, Any]:
    """The demo-style breaking release: price renamed, a new currency, a new required request field."""
    spec = copy.deepcopy(v1)
    product = schemas(spec)["Product"]
    product["properties"]["unit_price"] = product["properties"].pop("price")
    product["required"] = ["id", "unit_price", "currency"]
    product["properties"]["currency"]["enum"].append("JPY")
    schemas(spec)["NewProduct"]["properties"]["sku"] = {"type": "string"}
    schemas(spec)["NewProduct"]["required"].append("sku")
    return spec


def test_impact_names_consumer_interaction_and_field(v1: dict[str, Any], v2: dict[str, Any]) -> None:
    contract = web(
        interaction("get-product", "GET", "/products/10", body={
            "id": 1, "price": {"$type": "number"}, "currency": {"$enum": ["EUR", "USD"]}, "name": {"$type": "string", "$optional": True}}),
        interaction("get-product-lenient", "GET", "/products/11", body={"id": 1, "currency": {"$type": "string"}}),
        interaction("create", "POST", "/products", status=201, request_body={"name": "x", "price": 1.0, "currency": "EUR"}),
        interaction("create-with-sku", "POST", "/products", status=201, request_body={"name": "x", "price": 1.0, "currency": "EUR", "sku": "A"}),
        interaction("search", "GET", "/products/search", query={"q": "x"}),
    )
    report = analyse(v1, v2, [contract])
    assert not report.ok and report.affected_consumers == ["web"]
    hits = {(a["interaction_id"], a["field"], i.change.category) for i in report.blocking for a in i.affected}
    assert ("get-product", "$.price", "response-property-removed") in hits
    assert ("get-product", "$.currency", "response-enum-value-added") in hits
    assert ("create", "$.sku", "request-property-required-added") in hits
    assert not [h for h in hits if h[0] in ("get-product-lenient", "create-with-sku", "search")]
    text = report.to_text()
    assert "BLOCKING web / get-product (field $.price)" in text and "Breaking changes:" in text
    markdown = report.to_markdown()
    assert "#### Consumer impact" in markdown and "`get-product`" in markdown
    data = json.loads(json.dumps(report.to_dict()))
    assert data["ok"] is False and data["contracts_checked"] == 1 and data["blocking"]
    xml = report.to_junit_xml()
    assert "failures=" in xml and "get-product" in xml


def test_breaking_change_without_affected_consumers_is_ok(v1: dict[str, Any]) -> None:
    v2 = copy.deepcopy(v1)
    del v2["paths"]["/tree"]
    schemas(v2)["Product"]["required"].remove("name")
    contract = web(
        interaction("get", "GET", "/products/1", body={"id": 1, "name": {"$type": "string", "$optional": True}}),
        interaction("pets", "GET", "/pets/1", body={"petType": "cat"}),
    )
    report = analyse(v1, v2, [contract])
    assert report.breaking and not report.blocking and report.ok
    assert "no consumer interaction is affected" in report.to_text()
    assert 'failures="0"' in report.to_junit_xml()


def test_without_contracts_every_breaking_change_counts(v1: dict[str, Any], v2: dict[str, Any]) -> None:
    report = analyse(v1, v2)
    assert report.contracts_checked is None and not report.ok and report.impacts == []
    assert "no consumer contracts given" in report.to_text()
    assert 'failures="0"' not in report.to_junit_xml()
    non_breaking = copy.deepcopy(v1)
    non_breaking["paths"]["/new"] = {"get": {"responses": {"200": {"description": "ok"}}}}
    assert analyse(v1, non_breaking).ok


def test_operation_and_response_level_impact(v1: dict[str, Any]) -> None:
    v2 = copy.deepcopy(v1)
    del v2["paths"]["/tree"]
    del v2["paths"]["/products/{id}"]["get"]["responses"]["200"]
    v2["paths"]["/pets/{id}"]["get"]["responses"]["200"]["content"] = {"text/plain": {}}
    contract = web(
        interaction("tree", "GET", "/tree"),
        interaction("found", "GET", "/products/1", body={"id": 1}),
        interaction("missing", "GET", "/products/2", status=404),
        interaction("pet", "GET", "/pets/1", body={"petType": "cat"}),
        interaction("pet-no-body", "GET", "/pets/2"),
        interaction("search-literal", "GET", "/products/search", query={"q": "a"}),
    )
    report = analyse(v1, v2, [contract])
    hits = {a["interaction_id"]: (a["field"], i.change.category) for i in report.blocking for a in i.affected}
    assert hits == {
        "tree": ("", "path-removed"),
        "found": ("", "response-removed"),
        "pet": ("", "response-media-type-removed"),
    }


def test_parameter_impact(v1: dict[str, Any]) -> None:
    v2 = copy.deepcopy(v1)
    params = v2["paths"]["/products"]["get"]["parameters"]
    params[0]["schema"]["enum"] = ["lamps"]
    params.append({"name": "region", "in": "query", "required": True, "schema": {"type": "string"}})
    params.append({"name": "X-Tenant", "in": "header", "required": True, "schema": {"type": "string"}})
    v2["paths"]["/products/{id}"]["parameters"][0]["schema"] = {"type": "string", "format": "uuid", "enum": ["a"]}
    contract = web(
        interaction("desks", "GET", "/products", query={"category": "desks", "region": "eu"}, headers={"x-tenant": "t"}),
        interaction("lamps", "GET", "/products", query={"category": "lamps"}),
        interaction("any-category", "GET", "/products", query={"category": {"$type": "string", "$example": "lamps"}}),
        interaction("one", "GET", "/products/1"),
    )
    report = analyse(v1, v2, [contract])
    hits = {(a["interaction_id"], a["field"]) for i in report.blocking for a in i.affected}
    assert hits == {
        ("desks", "category"),
        ("lamps", "region"), ("lamps", "X-Tenant"),
        ("any-category", "region"), ("any-category", "X-Tenant"),
        ("one", "id"),
    }


def test_request_body_impact_precision(v1: dict[str, Any]) -> None:
    v1 = copy.deepcopy(v1)
    schemas(v1)["NewProduct"].pop("additionalProperties")
    schemas(v1)["NewProduct"]["properties"]["note"] = {"type": "string", "nullable": True}
    schemas(v1)["NewProduct"]["properties"]["count"] = {"type": "number"}
    v2 = copy.deepcopy(v1)
    new = schemas(v2)["NewProduct"]
    new["additionalProperties"] = False
    new["properties"]["note"] = {"type": "string"}
    new["properties"]["count"] = {"type": "integer"}
    new["properties"]["currency"]["enum"] = ["EUR"]
    new["required"].append("tags")
    base = {"name": "x", "price": 1.0}
    contract = web(
        interaction("sends-extra", "POST", "/products", status=201, request_body={**base, "currency": "EUR", "colour": "red", "tags": ["a"]}),
        interaction("sends-null", "POST", "/products", status=201, request_body={**base, "currency": "EUR", "tags": ["a"],
                                                                                 "note": {"$type": "string", "$nullable": True}}),
        interaction("sends-usd", "POST", "/products", status=201, request_body={**base, "currency": {"$enum": ["EUR", "USD"]}, "tags": ["a"]}),
        interaction("sends-decimal", "POST", "/products", status=201, request_body={**base, "currency": "EUR", "tags": ["a"],
                                                                                    "count": {"$type": "number"}}),
        interaction("sends-int", "POST", "/products", status=201, request_body={**base, "currency": "EUR", "tags": ["a"],
                                                                                "count": {"$type": "integer"}}),
        interaction("no-tags", "POST", "/products", status=201, request_body={**base, "currency": "EUR"}),
        interaction("optional-tags", "POST", "/products", status=201, request_body={**base, "currency": "EUR",
                                                                                    "tags": {"$eachLike": "a", "$optional": True}}),
        interaction("no-body", "POST", "/products", status=201),
    )
    report = analyse(v1, v2, [contract])
    hits = {(a["interaction_id"], a["field"]) for i in report.blocking for a in i.affected}
    assert hits == {
        ("sends-extra", "$.colour"),
        ("sends-null", "$.note"),
        ("sends-usd", "$.currency"),
        ("sends-decimal", "$.count"),
        ("no-tags", "$.tags"),
        ("optional-tags", "$.tags"),
    }


def test_request_body_required_impact(v1: dict[str, Any]) -> None:
    v1 = copy.deepcopy(v1)
    v1["paths"]["/tree"]["get"]["requestBody"] = {"content": {"application/json": {"schema": {"type": "object"}}}}
    v2 = copy.deepcopy(v1)
    v2["paths"]["/tree"]["get"]["requestBody"]["required"] = True
    v2["paths"]["/products"]["post"]["requestBody"]["content"] = {"text/csv": {}}
    contract = web(
        interaction("tree-no-body", "GET", "/tree"),
        interaction("tree-body", "GET", "/tree", request_body={"a": 1}),
        interaction("create", "POST", "/products", status=201, request_body={"name": "x", "price": 1.0, "currency": "EUR"}),
    )
    hits = {(a["interaction_id"], a["field"]) for i in analyse(v1, v2, [contract]).blocking for a in i.affected}
    assert hits == {("tree-no-body", "$"), ("create", "$")}


def test_response_impact_precision(v1: dict[str, Any]) -> None:
    v2 = copy.deepcopy(v1)
    product = schemas(v2)["Product"]
    product["properties"]["discount"] = {"type": "string"}  # number -> string
    product["properties"]["id"] = {"type": "number"}  # integer -> number
    product["properties"]["name"]["nullable"] = True
    product["properties"]["currency"].pop("enum")
    product["properties"]["tags"]["items"] = {"type": "integer"}
    contract = web(
        interaction("strict", "GET", "/products/1", body={
            "id": {"$type": "integer"}, "name": {"$type": "string"}, "currency": {"$enum": ["EUR"]},
            "discount": {"$type": "number", "$optional": True}, "tags": {"$eachLike": "a"}}),
        interaction("lenient", "GET", "/products/2", body={
            "id": {"$type": "number"}, "name": {"$type": "string", "$nullable": True}, "currency": {"$type": "string"},
            "discount": {"$type": "any", "$optional": True}}),
        interaction("opaque", "GET", "/products/3", body={"$type": "object"}),
        interaction("opaque-tags", "GET", "/products/4", body={"tags": {"$type": "array"}}),
    )
    report = analyse(v1, v2, [contract])
    hits = {(a["interaction_id"], a["field"]) for i in report.blocking for a in i.affected}
    assert hits == {
        ("strict", "$.id"), ("strict", "$.name"), ("strict", "$.currency"), ("strict", "$.discount"), ("strict", "$.tags[*]"),
    }


def test_response_removed_property_with_descendants_and_opaque_ancestor(v1: dict[str, Any]) -> None:
    v1 = copy.deepcopy(v1)
    schemas(v1)["Product"]["properties"]["dims"] = {"type": "object", "properties": {
        "w": {"type": "number"}, "h": {"type": "number"}}, "required": ["w", "h"]}
    v2 = copy.deepcopy(v1)
    del schemas(v2)["Product"]["properties"]["dims"]["properties"]["w"]
    v3 = copy.deepcopy(v1)
    del schemas(v3)["Product"]["properties"]["dims"]
    contract = web(
        interaction("reads-w", "GET", "/products/1", body={"dims": {"w": 1.0}}),
        interaction("reads-h", "GET", "/products/2", body={"dims": {"h": 1.0}}),
        interaction("opaque-dims", "GET", "/products/3", body={"dims": {"$type": "object"}}),
        interaction("like-dims", "GET", "/products/4", body={"dims": {"$like": {"h": 1.0}}}),
    )
    hits = {(a["interaction_id"], a["field"]) for i in analyse(v1, v2, [contract]).blocking for a in i.affected}
    assert hits == {("reads-w", "$.dims.w"), ("opaque-dims", "$.dims")}
    hits = {(a["interaction_id"], a["field"]) for i in analyse(v1, v3, [contract]).blocking for a in i.affected}
    assert hits == {("reads-w", "$.dims"), ("reads-h", "$.dims"), ("opaque-dims", "$.dims"), ("like-dims", "$.dims")}


def test_quoted_field_names_and_report_shapes(v1: dict[str, Any]) -> None:
    v1 = copy.deepcopy(v1)
    schemas(v1)["NewProduct"].pop("additionalProperties")
    v2 = copy.deepcopy(v1)
    schemas(v2)["NewProduct"]["additionalProperties"] = False
    contract = web(interaction("odd", "POST", "/products", status=201,
                               request_body={"name": "x", "price": 1.0, "currency": "EUR", "odd key": 1}))
    report = analyse(v1, v2, [contract])
    assert [a["field"] for i in report.blocking for a in i.affected] == ['$["odd key"]']
    change = report.blocking[0].change
    assert str(change).startswith("BREAKING POST /products [request.body] $")
    assert change.to_dict()["category"] == "request-additional-properties-restricted"
    assert report.non_breaking == [] and DiffReport([], [], 0).to_markdown().endswith("No changes.\n")


def test_an_operation_that_cannot_be_compared_counts_as_breaking(v1: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    import contractsentinel.diff as module

    original = module._Differ._responses

    def flaky(self: Any, a: Any, b: Any) -> None:
        if b.path_template == "/tree":
            raise RuntimeError("unexpected shape")
        original(self, a, b)

    monkeypatch.setattr(module._Differ, "_responses", flaky)
    contract = web(interaction("tree", "GET", "/tree", body={"name": "x"}), interaction("pets", "GET", "/pets/1"))
    report = analyse(v1, copy.deepcopy(v1), [contract])
    failed = only(report.changes, "comparison-failed")
    assert failed.breaking and "could not compare GET /tree (RuntimeError: unexpected shape)" in failed.message
    assert not report.ok and [a["interaction_id"] for i in report.blocking for a in i.affected] == ["tree"]


def test_malformed_specs_diff_without_crashing(v1: dict[str, Any]) -> None:
    broken = copy.deepcopy(v1)
    schemas(broken)["Product"]["required"] = "id"
    schemas(broken)["Product"]["properties"]["tags"] = {"type": "array", "items": "x"}
    schemas(broken)["Pet"]["oneOf"] = "nope"
    broken["paths"]["/products"]["get"]["parameters"] = "junk"
    changes = diff_specs(v1, broken)
    assert ("response-property-optional", "$.name") in categories(changes, "breaking")
    assert all(c.category != "comparison-failed" for c in changes)
    assert analyse(broken, v1, [web(interaction("p", "GET", "/products/1", body={"id": 1}))]).to_text()
