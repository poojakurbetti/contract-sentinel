"""Tests for contractsentinel.pact: Pact v2/v3 import and export, with honest warnings."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from contractsentinel.contract import Contract
from contractsentinel.matchers import MISSING, example_of, match
from contractsentinel.pact import PactError, export_pact, import_pact

PACT_V2 = Path(__file__).parent / "fixtures" / "platform" / "pact-v2.json"

PACT_V3: dict[str, Any] = {
    "consumer": {"name": "web-shop"},
    "provider": {"name": "product-service"},
    "interactions": [
        {
            "description": "List products",
            "providerStates": [{"name": "products exist", "params": {"count": 2}}, {"name": "user logged in"}],
            "request": {
                "method": "GET",
                "path": "/products",
                "query": {"category": ["lamps"], "page": "2"},
                "headers": {"X-Trace": ["a", "b"]},
                "matchingRules": {
                    "query": {"category": {"matchers": [{"match": "regex", "regex": "^[a-z]+$"}]}},
                    "header": {"X-Trace": {"matchers": [{"match": "type"}]}},
                },
                "generators": {"query": {"page": {"type": "RandomInt"}}},
            },
            "response": {
                "status": "200",
                "body": {
                    "items": [{"id": 1, "price": 9.5, "code": "ab", "active": True, "parent": None, "extra": {"a": 1}}],
                    "total": 2,
                    "choice": "x",
                    "$weird": 1,
                    "empty": [],
                },
                "matchingRules": {
                    "body": {
                        "$.items": {"matchers": [{"match": "type", "min": 1, "max": 10}]},
                        "$.items[*].id": {"matchers": [{"match": "integer"}]},
                        "$.items[*].price": {"matchers": [{"match": "number"}]},
                        "$.items[*].code": {"matchers": [{"match": "regex", "regex": "^[a-z]+$"},
                                                         {"match": "type"}], "combine": "AND"},
                        "$.items[*].active": {"matchers": [{"match": "boolean"}]},
                        "$.items[*].parent": {"matchers": [{"match": "null"}]},
                        "$.total": {"matchers": [{"match": "integer"}, {"match": "decimal"}], "combine": "OR"},
                        "$.choice": {"matchers": [{"match": "equality"}]},
                        "$['$weird']": {"matchers": [{"match": "type"}]},
                        "$.empty": {"matchers": [{"match": "type"}]},
                        "$..broken": {"matchers": [{"match": "type"}]},
                    },
                    "status": {"matchers": [{"match": "statusCode", "status": "success"}]},
                },
            },
        }
    ],
    "messages": [
        {
            "description": "Price changed",
            "providerStates": [{"name": "product 10 exists"}],
            "contents": {"productId": 10, "price": 12.5},
            "metadata": {"channel": "product.price", "contentType": "application/json", "key": "p-10"},
            "matchingRules": {
                "body": {"$.productId": {"matchers": [{"match": "integer"}]}},
                "metadata": {"key": {"matchers": [{"match": "regex", "regex": "^p-\\d+$"}]}},
            },
            "generators": {"body": {"$.productId": {"type": "RandomInt"}}},
        }
    ],
    "metadata": {"pactSpecification": {"version": "3.0.0"}},
}


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------


def test_import_v2_file() -> None:
    contract, warnings = import_pact(PACT_V2)
    assert (contract.consumer, contract.provider) == ("web-shop", "product-service")
    assert contract.metadata == {"imported_from": "pact", "pact_specification": "2.0.0"}
    it = contract.interactions[0]
    assert it.id == "a-request-for-product-10" and [s.name for s in it.given] == ["product 10 exists"]
    assert it.request.method == "GET"
    assert it.request.path == {"$regex": r"^/products/\d+$", "$example": "/products/10"}
    assert it.request.query == {"fields": ["name", "price"], "lang": {"$regex": "^[a-z]{2}$", "$example": "en"}}
    assert it.request.headers["Accept"]["$regex"] == "application/.*json"
    body = it.response.body
    assert body["id"] == {"$type": "number", "$example": 10}
    assert body["price"] == {"$type": "number", "$example": 19.99}
    assert body["tags"] == {"$eachLike": {"$type": "string", "$example": "light"}, "$minItems": 1}
    assert body["sku"] == {"$regex": r"^[A-Z]{3}-\d{3}$", "$example": "ABC-123"}
    assert match(body["note"], "ships: free shipping") == [] and match(body["note"], "nope") != []
    assert body["meta"] == {"$like": {"weight": 1.5, "colour": "black"}}
    assert body["since"] == {"$type": "string", "$example": "2024-01-01"}
    assert body["kind"] == "lamp"
    assert any("date matcher" in w for w in warnings)
    assert any("'contentType' has no ContractSentinel equivalent" in w for w in warnings)
    assert any("'$.weird' not understood" in w for w in warnings)
    assert match(body, example_of(body)) == []
    assert contract.lint() == []


def test_import_v3_with_states_messages_combine_and_generators() -> None:
    contract, warnings = import_pact(json.dumps(PACT_V3))
    it = contract.interactions[0]
    assert [(s.name, s.params) for s in it.given] == [("products exist", {"count": 2}), ("user logged in", {})]
    assert it.request.query == {"category": {"$regex": "^[a-z]+$", "$example": "lamps"}, "page": "2"}
    assert it.request.headers == {"X-Trace": {"$type": "string", "$example": "a, b"}}
    assert it.response.status == 200
    assert set(it.response.body) == {"$fields"}  # a field named "$weird" must not look like a matcher
    body = it.response.body["$fields"]
    items = body["items"]
    assert items["$minItems"] == 1 and items["$maxItems"] == 10
    item = items["$eachLike"]
    assert item["id"] == {"$type": "integer", "$example": 1}
    assert item["price"] == {"$type": "number", "$example": 9.5}
    assert item["code"] == {"$regex": "^[a-z]+$", "$example": "ab", "$type": "string"}
    assert item["active"] == {"$type": "boolean", "$example": True}
    assert item["parent"] is None
    assert item["extra"] == {"a": {"$type": "number", "$example": 1}}
    assert body["total"] == {"$oneOf": [{"$type": "integer", "$example": 2}, {"$type": "number", "$example": 2}]}
    assert body["choice"] == "x"
    assert body["$weird"] == {"$type": "number", "$example": 1}
    assert body["empty"] == {"$eachLike": {"$type": "any"}, "$minItems": 0}
    message = contract.messages[0]
    assert message.id == "price-changed" and message.channel == "product.price"
    assert message.payload == {"productId": {"$type": "integer", "$example": 10}, "price": 12.5}
    assert message.metadata == {"contentType": "application/json", "key": {"$regex": r"^p-\d+$", "$example": "p-10"}}
    assert any("generators are not imported" in w for w in warnings)
    assert any("'$..broken' could not be parsed" in w for w in warnings)
    assert any("unknown matching-rule category 'status'" in w for w in warnings)
    assert contract.lint() == []


def test_import_v4_best_effort() -> None:
    pact = {
        "consumer": {"name": "a"}, "provider": {"name": "b"},
        "interactions": [
            {"type": "Synchronous/HTTP", "description": "get thing",
             "request": {"method": "GET", "path": "/thing", "headers": {"Accept": ["application/json"]}},
             "response": {"status": 200, "body": {"content": {"id": 1}, "contentType": "application/json", "encoded": False},
                          "matchingRules": {"body": {"$.id": {"matchers": [{"match": "integer"}]}}}}},
            {"type": "Asynchronous/Messages", "description": "thing created",
             "contents": {"content": {"id": 1}, "contentType": "application/json"}, "metadata": {"topic": "things"}},
            {"type": "Synchronous/Messages", "description": "ask",
             "request": {"contents": {"content": {"q": 1}, "contentType": "application/json"}}},
            {"type": "Synchronous/HTTP", "description": "binary",
             "request": {"method": "POST", "path": "/bin", "body": {"content": "AAE=", "contentType": "application/octet-stream", "encoded": "base64"}},
             "response": {"status": 204}},
        ],
        "metadata": {"pactSpecification": {"version": "4.0"}},
    }
    contract, warnings = import_pact(pact)
    assert contract.interactions[0].response.body == {"id": {"$type": "integer", "$example": 1}}
    assert contract.interactions[0].request.headers == {"Accept": "application/json"}
    assert [m.channel for m in contract.messages] == ["things", ""]
    assert contract.messages[1].payload == {"q": 1}
    assert contract.interactions[1].request.body == "AAE="
    assert any("best-effort" in w for w in warnings)
    assert any("synchronous messages" in w for w in warnings)
    assert any("encoded (binary)" in w for w in warnings)


def test_import_edge_values() -> None:
    pact = {
        "consumer": {"name": "a"}, "provider": {"name": "b"},
        "interactions": [
            {"description": "edge", "request": {"method": "POST", "path": "/x", "body": [1, {"a": "b"}], "query": "a=1&a=2",
                                                "matchingRules": {"$.query.a": {"match": "regex", "regex": "\\d"}}},
             "response": {"status": 200, "body": {"n": 5, "list": [{"x": 1}], "obj": {"k": "v"}, "plain": {"$id": 1}},
                          "matchingRules": {"$.body.n": {"match": "regex", "regex": "\\d"},
                                            "$.body.list": {"match": "type"},
                                            "$.body.list[*].x": {"match": "integer"},
                                            "$.body.obj": {"match": "type"},
                                            "$.body.obj.k": {"match": "regex", "regex": "v+"}}}},
            {"description": "edge", "request": {"path": "/y"}, "response": {}},
        ],
    }
    contract, warnings = import_pact(pact)
    first, second = contract.interactions
    assert first.request.body == [1, {"a": "b"}]
    assert first.request.query == {"a": ["1", "2"]}
    body = first.response.body
    assert body["n"] == {"$type": "number", "$example": 5}
    assert body["list"] == {"$eachLike": {"x": {"$type": "integer", "$example": 1}}}
    assert body["obj"] == {"k": {"$regex": "v+", "$example": "v"}}
    assert body["plain"] == {"$fields": {"$id": 1}}
    assert second.id == "edge-2" and second.request.method == "GET" and second.response.status == 200
    assert any("regex matcher on a non-string value" in w for w in warnings)
    assert any("repeated query parameter 'a'" in w for w in warnings)
    assert contract.metadata["pact_specification"] == "2.0.0"


@pytest.mark.parametrize(
    ("pact", "message"),
    [
        ("{not json", "not valid JSON"),
        ("[1, 2]", "must be a JSON object"),
        ("/no/such/pact.json", "not found"),
        (42, "cannot read"),
        ({"consumer": {"name": "a"}}, "consumer.name and provider.name"),
        ({"consumer": "a", "provider": "b"}, "consumer.name and provider.name"),
        ({"consumer": {"name": "a"}, "provider": {"name": "b"}, "interactions": ["x"]}, r"interactions\[0\]"),
        ({"consumer": {"name": "a"}, "provider": {"name": "b"}, "messages": ["x"]}, r"messages\[0\]"),
        ({"consumer": {"name": "a"}, "provider": {"name": "b"},
          "interactions": [{"request": {"path": "/"}, "response": {"status": "ok"}}]}, "status must be a number"),
    ],
)
def test_import_errors_are_clear(pact: Any, message: str) -> None:
    with pytest.raises(PactError, match=message):
        import_pact(pact)


def test_import_from_path_objects(tmp_path: Path) -> None:
    assert import_pact(str(PACT_V2))[0].consumer == "web-shop"
    with pytest.raises(PactError, match="cannot read"):
        import_pact(tmp_path)


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

RICH: dict[str, Any] = {
    "consumer": "web-shop",
    "provider": "product-service",
    "interactions": [
        {
            "id": "get-product",
            "description": "get product",
            "given": [{"state": "product exists", "params": {"id": 10}}, "logged in"],
            "strict": True,
            "request": {
                "method": "GET",
                "path": {"$regex": r"^/products/\d+$", "$example": "/products/10"},
                "query": {"q": {"$regex": "^[a-z]+$", "$example": "lamp"}, "lang": {"$enum": ["en", "de"]},
                          "page": {"$type": "string", "$example": "1"}, "ids": ["1", "2"],
                          "opt": {"$type": "string", "$example": "x", "$optional": True, "$minLength": 1}},
                "headers": {"Accept": "application/json", "X-Id": {"$equals": "abc"}},
            },
            "response": {
                "status": 200,
                "headers": {"Content-Type": {"$regex": "^application/json", "$example": "application/json"}},
                "body": {
                    "id": {"$type": "integer", "$example": 10},
                    "name": {"$type": "string", "$example": "Lamp", "$minLength": 1},
                    "price": {"$type": "number", "$min": 0, "$example": 9.5},
                    "currency": {"$enum": ["EUR", "USD"]},
                    "rating": {"$enum": [1, 2, 3]},
                    "discount": {"$type": "number", "$optional": True, "$nullable": True},
                    "promo": {"$type": "string", "$optional": True, "$example": "SALE"},
                    "created": {"$format": "date-time"},
                    "tags": {"$eachLike": {"$type": "string", "$example": "x"}, "$minItems": 2, "$maxItems": 5},
                    "items": {"$eachLike": {"sku": {"$regex": "^[A-Z]+$", "$example": "AB"}, "kind": "book",
                                            "fixed": {"$equals": 1}}},
                    "meta": {"$like": {"a": 1, "nested": {"b": "x"}, "list": [{"c": True}], "m": {"$type": "integer", "$example": 3}}},
                    "list_like": {"$like": [1]},
                    "empty_like": {"$like": []},
                    "like_matcher": {"$like": {"$type": "string", "$example": "z"}},
                    "scalar_like": {"$like": "s"},
                    "choice": {"$oneOf": [{"$type": "string"}, {"$type": "integer"}]},
                    "anything": {"$type": "any", "$example": {"x": 1}},
                    "nothing": {"$type": "null"},
                    "closed": {"$fields": {"a": 1}, "$strict": True},
                    "pair": [1, {"$type": "string", "$example": "b"}],
                    "flag": {"$type": "boolean", "$example": False},
                    "obj": {"$type": "object", "$example": {"k": 1}},
                },
            },
        }
    ],
    "messages": [
        {"id": "price-changed", "description": "price changed", "channel": "product.price",
         "given": ["product exists"],
         "payload": {"productId": {"$type": "integer", "$example": 10}},
         "metadata": {"contentType": "application/json", "key": {"$regex": "^p-\\d+$", "$example": "p-10"}}},
    ],
}


def test_export_v3_rules_and_honest_warnings() -> None:
    contract = Contract.from_dict(RICH)
    pact, warnings = export_pact(contract)
    assert pact["metadata"]["pactSpecification"]["version"] == "3.0.0"
    interaction = pact["interactions"][0]
    assert interaction["providerStates"] == [{"name": "product exists", "params": {"id": 10}}, {"name": "logged in"}]
    request, response = interaction["request"], interaction["response"]
    assert request["path"] == "/products/10"
    assert request["query"] == {"q": ["lamp"], "lang": ["en"], "page": ["1"], "ids": ["1", "2"], "opt": ["x"]}
    assert request["headers"] == {"Accept": "application/json", "X-Id": "abc"}
    rules = request["matchingRules"]
    assert rules["path"]["matchers"] == [{"match": "regex", "regex": r"^/products/\d+$"}]
    assert rules["query"]["lang"]["matchers"] == [{"match": "regex", "regex": "^(?:en|de)$"}]
    assert rules["query"]["page"]["matchers"] == [{"match": "type"}]
    body_rules = response["matchingRules"]["body"]
    assert body_rules["$.id"]["matchers"] == [{"match": "integer"}]
    assert body_rules["$.price"]["matchers"] == [{"match": "number"}]
    assert body_rules["$.currency"]["matchers"] == [{"match": "regex", "regex": "^(?:EUR|USD)$"}]
    assert body_rules["$.tags"]["matchers"] == [{"match": "type", "min": 2, "max": 5}]
    assert body_rules["$.items[*].kind"]["matchers"] == [{"match": "equality"}]
    assert body_rules["$.items[*].fixed"]["matchers"] == [{"match": "equality"}]
    assert body_rules["$.meta"]["matchers"] == [{"match": "type"}]
    assert body_rules["$.meta.list"]["matchers"] == [{"match": "type", "min": 1}]
    assert body_rules["$.meta.m"]["matchers"] == [{"match": "integer"}]
    assert body_rules["$.list_like"]["matchers"] == [{"match": "type", "min": 1}]
    assert response["headers"] == {"Content-Type": "application/json"}
    assert response["matchingRules"]["header"]["Content-Type"]["matchers"][0]["match"] == "regex"
    body = response["body"]
    assert "discount" not in body and body["promo"] == "SALE" and body["tags"] == ["x", "x"]
    assert body["empty_like"] == [] and body["nothing"] is None and body["pair"] == [1, "b"]
    text = "\n".join(warnings)
    for expected in (
        "$.discount: optional field omitted",
        "$.promo: $optional cannot be expressed",
        "$.price: numeric bounds ($min)",
        "$.name: length bounds ($minLength)",
        "$.currency: $enum",
        "$.rating: $enum [1, 2, 3] cannot be expressed",
        "$.created: $format date-time has no Pact equivalent",
        "$.choice: $oneOf with 2 shapes",
        "$.anything: $type any cannot be expressed",
        "$.closed: $strict cannot be expressed",
        "strict matching cannot be expressed",
        "opt: $optional cannot be expressed",
        "opt: only the type of this value is checked",
        "separate message pact",
    ):
        assert expected in text, expected
    message = pact["messages"][0]
    assert message["contents"] == {"productId": 10}
    assert message["metadata"] == {"contentType": "application/json", "key": "p-10", "channel": "product.price"}
    assert message["matchingRules"]["metadata"]["key"]["matchers"][0]["regex"] == "^p-\\d+$"
    assert message["providerStates"] == [{"name": "product exists"}]
    json.dumps(pact)


def test_export_v2_shape_and_warnings() -> None:
    contract = Contract.from_dict(RICH)
    pact, warnings = export_pact(contract, spec_version="2")
    assert pact["metadata"]["pactSpecification"]["version"] == "2.0.0" and "messages" not in pact
    interaction = pact["interactions"][0]
    assert interaction["providerState"] == "product exists"
    request = interaction["request"]
    assert request["query"] == "q=lamp&lang=en&page=1&ids=1&ids=2&opt=x"
    assert request["matchingRules"]["$.path"] == {"match": "regex", "regex": r"^/products/\d+$"}
    assert request["matchingRules"]["$.query.q"] == {"match": "regex", "regex": "^[a-z]+$"}
    rules = interaction["response"]["matchingRules"]
    assert rules["$.body.id"] == {"match": "type"} and rules["$.body.tags"] == {"match": "type", "min": 2, "max": 5}
    assert rules["$.headers.Content-Type"]["match"] == "regex"
    text = "\n".join(warnings)
    assert "Pact v2 cannot tell integers from decimals" in text
    assert "Pact v2 only checks its type" in text
    assert "one provider state without parameters" in text
    assert "Pact v2 has no message interactions; not exported: price-changed" in text


@pytest.mark.parametrize("version", ["3.0.0", "2.0.0"])
def test_round_trip_keeps_what_pact_can_express(version: str) -> None:
    original = Contract.from_dict({
        "consumer": "a", "provider": "b",
        "interactions": [{
            "id": "get-thing", "description": "get thing", "given": ["thing exists"],
            "request": {"method": "POST", "path": {"$regex": r"^/things/\d+$", "$example": "/things/1"},
                        "query": {"q": {"$regex": "^[a-z]+$", "$example": "abc"}},
                        "headers": {"Content-Type": "application/json"},
                        "body": {"name": {"$type": "string", "$example": "n"}}},
            "response": {"status": 201, "body": {
                "id": {"$type": "integer", "$example": 1},
                "code": {"$regex": "^[A-Z]+$", "$example": "AB"},
                "price": {"$type": "number", "$example": 1.5},
                "tags": {"$eachLike": {"$type": "string", "$example": "t"}, "$minItems": 0},
                "rows": {"$eachLike": {"id": {"$type": "integer", "$example": 1}, "kind": "row"}},
                "ok": True,
            }},
        }],
    })
    pact, _ = export_pact(original, spec_version=version)
    back, warnings = import_pact(pact)
    assert warnings == []
    it, orig = back.interactions[0], original.interactions[0]
    assert it.request.path == orig.request.path and it.request.query == orig.request.query
    assert [s.name for s in it.given] == ["thing exists"]
    for sample in (example_of(orig.response.body), {**example_of(orig.response.body), "id": 2, "code": "XYZ", "tags": []}):
        assert match(it.response.body, sample) == [], sample
    assert match(it.response.body, {**example_of(orig.response.body), "code": "lower"}) != []
    if version == "3.0.0":
        assert match(it.response.body, {**example_of(orig.response.body), "rows": [{"id": 1, "kind": "other"}]}) != []
    assert example_of(it.request.body) == example_of(orig.request.body)


def test_export_rejects_unknown_versions_and_handles_edges() -> None:
    contract = Contract.from_dict({"consumer": "a", "provider": "b", "interactions": [
        {"id": "x", "request": {"path": {"$type": "string", "$example": "/x"}}, "response": {"status": 204}}],
        "messages": [{"id": "m", "payload": {"$optional": True, "$type": "string"}}]})
    for bad in ("4.0.0", "1", "latest", ""):
        with pytest.raises(PactError, match="unsupported Pact specification"):
            export_pact(contract, spec_version=bad)
    pact, warnings = export_pact(contract, spec_version="v3")
    assert pact["interactions"][0]["request"]["path"] == "/x"
    assert any("path matcher without $regex" in w for w in warnings)
    assert pact["messages"][0]["contents"] == "example"
    assert "metadata" in pact["messages"][0] and "channel" not in pact["messages"][0]["metadata"]
    assert MISSING is not None


def test_imported_contract_is_a_normal_contract() -> None:
    contract, _ = import_pact(copy.deepcopy(PACT_V3))
    assert Contract.from_dict(contract.to_dict()).content_hash() == contract.content_hash()


def test_malformed_matchers_become_literals_with_warnings() -> None:
    pact = {
        "consumer": {"name": "a"}, "provider": {"name": "b"},
        "interactions": [{
            "description": "odd rules",
            "request": {"method": "GET", "path": "/x"},
            "response": {"status": 200, "body": {"list": [1], "code": "ab", "n": "x", "inc": "y", "k": 1},
                         "matchingRules": {"body": {
                             "$.list": {"matchers": [{"match": "type", "min": "x"}]},
                             "$.code": {"matchers": [{"match": "regex", "regex": "("}]},
                             "$.n": {"matchers": [{"match": "regex"}]},
                             "$.inc": {"matchers": [{"match": "include", "value": 5}]},
                             "$.k": {"matchers": [{"match": 7}]},
                         }}},
        }],
    }
    contract, warnings = import_pact(pact)
    assert contract.interactions[0].response.body == {"list": [1], "code": "ab", "n": "x", "inc": "y", "k": 1}
    text = "\n".join(warnings)
    for expected in ("'min' must be a non-negative integer", "invalid regex '('", "regex matcher without a regex string",
                     "include matcher without a string value", "matcher type 7 is not a string"):
        assert expected in text, expected


def test_unexpected_import_errors_name_the_interaction(monkeypatch: pytest.MonkeyPatch) -> None:
    import contractsentinel.pact as module

    def explode(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("surprise")

    monkeypatch.setattr(module._Importer, "interaction", explode)
    with pytest.raises(PactError, match=r"interactions\[0\]: cannot import \(RuntimeError: surprise\)"):
        import_pact(PACT_V2)
    with pytest.raises(PactError, match="'interactions' must be a list"):
        import_pact({"consumer": {"name": "a"}, "provider": {"name": "b"}, "interactions": 1.5})
