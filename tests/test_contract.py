"""Tests for the contract model (contractsentinel.contract)."""

from __future__ import annotations

import json

import pytest

from contractsentinel.contract import (
    Contract,
    ContractError,
    HttpRequest,
    HttpResponse,
    Interaction,
    MessageInteraction,
    ProviderState,
    lint_file,
    lint_text,
    load_contracts,
)
from contractsentinel.matchers import MISSING

YAML = """
contractsentinel: 1
consumer: web-shop
provider: product-service
metadata: {team: shop}
interactions:
  - id: get-product
    description: fetch one product
    given:
      - state: product exists
        params: {id: 10}
    request:
      method: get
      path: {$regex: "^/products/\\\\d+$", $example: /products/10}
      query: {expand: "true", tag: [a, b]}
      headers: {Accept: application/json}
    response:
      status: 200
      headers: {Content-Type: application/json}
      body:
        id: {$type: integer, $example: 10}
        name: {$type: string, $example: Desk lamp}
        discount: {$type: number, $optional: true, $nullable: true}
  - description: create a product
    given: product store is empty
    strict: true
    request:
      method: POST
      path: /products
      body: {name: {$type: string, $example: Lamp}}
    response: {status: 201}
messages:
  - id: price-changed
    description: price change event
    channel: product.price.changed
    given: [product exists]
    payload:
      productId: {$type: integer, $example: 10}
    metadata: {topic: prices}
"""


@pytest.fixture
def contract() -> Contract:
    return Contract.loads(YAML)


def minimal(**extra):
    data = {"consumer": "a", "provider": "b", "interactions": [{"request": {"path": "/x"}, "response": {"status": 200}}]}
    data.update(extra)
    return data


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def test_parse_full_contract(contract):
    assert (contract.consumer, contract.provider) == ("web-shop", "product-service")
    assert contract.metadata == {"team": "shop"}
    get, create = contract.interactions
    assert get.id == "get-product" and get.description == "fetch one product"
    assert get.request.method == "GET"  # upper-cased
    assert get.given == [ProviderState("product exists", {"id": 10})]
    assert get.strict is None
    assert create.id == "create-a-product"  # slug of the description
    assert create.given == [ProviderState("product store is empty")]
    assert create.strict is True
    assert create.response.body is MISSING
    message = contract.messages[0]
    assert message.channel == "product.price.changed" and message.metadata == {"topic": "prices"}
    assert contract.provider_states == ["product exists", "product store is empty"]


def test_examples(contract):
    get = contract.interaction("get-product")
    assert get.request.example_path == "/products/10"
    assert get.request.example_query() == {"expand": "true", "tag": ["a", "b"]}
    assert get.request.example_headers() == {"Accept": "application/json"}
    assert get.request.example_body() is MISSING
    assert get.response.example_headers() == {"Content-Type": "application/json"}
    assert get.response.example_body() == {"id": 10, "name": "Desk lamp"}
    assert contract.interaction("create-a-product").request.example_body() == {"name": "Lamp"}
    assert contract.interaction("create-a-product").response.example_body() is MISSING


def test_defaults_for_minimal_interaction():
    contract = Contract.from_dict(minimal())
    item = contract.interactions[0]
    assert item.id == "interaction-1" and item.description == "interaction 1"
    assert item.request.method == "GET" and item.request.query == {} and item.given == []
    message = Contract.from_dict({"consumer": "a", "provider": "b", "messages": [{"payload": {}}]}).messages[0]
    assert message.id == "message-1" and message.channel == "" and message.given == []


def test_lookup_errors(contract):
    with pytest.raises(KeyError):
        contract.interaction("nope")
    with pytest.raises(KeyError):
        contract.message("nope")
    assert contract.message("price-changed").id == "price-changed"


@pytest.mark.parametrize(
    "data, message",
    [
        (["not", "a", "mapping"], "must be a mapping at the top level"),
        ({"provider": "b"}, "needs a 'consumer' name"),
        ({"consumer": "a", "provider": 3}, "needs a 'provider' name"),
        ({"contractsentinel": 2, "consumer": "a", "provider": "b"}, "unsupported contract format version 2"),
        (minimal(interactions=["x"]), r"interactions\[0\] must be a mapping"),
        (minimal(interactions=[{"request": {}, "response": {"status": 200}}]), "request needs at least a path"),
        (minimal(interactions=[{"request": {"path": "/"}, "response": {}}]), "response needs a status"),
        (minimal(interactions=[{"request": {"path": "/"}, "response": {"status": "ok"}}]), "status must be a number"),
        (minimal(interactions=[{"given": [5], "request": {"path": "/"}, "response": {"status": 200}}]),
         "provider state must be a string"),
        (minimal(messages=["x"]), r"messages\[0\] must be a mapping"),
        (minimal(messages=[{"id": "m"}]), "needs a payload spec"),
        (minimal(interactions=[{"id": "d", "request": {"path": "/"}, "response": {"status": 200}}],
                 messages=[{"id": "d", "payload": {}}]), "duplicate interaction id 'd'"),
        ({"consumer": "a", "provider": "b", "interaction": []}, "did you mean 'interactions'"),
        (minimal(interactions=[{"request": {"methd": "GET", "path": "/"}, "response": {"status": 200}}]),
         "did you mean 'method'"),
        (minimal(interactions=[{"request": {"path": "/"}, "response": {"status": 200, "zzz": 1}}]), "allowed:"),
        (minimal(messages=[{"id": "m", "payloads": {}}]), "did you mean 'payload'"),
        (minimal(interactions=[{"id": "x", "request": {"path": "/"}, "response": {"status": 200}, "givn": []}]),
         "did you mean 'given'"),
    ],
)
def test_malformed_contracts_raise_contract_error(data, message):
    with pytest.raises(ContractError, match=message):
        Contract.from_dict(data)


def test_loads_rejects_bad_yaml_and_accepts_json():
    with pytest.raises(ContractError, match="not valid YAML/JSON"):
        Contract.loads("consumer: [unclosed")
    with pytest.raises(ContractError, match="must be a mapping"):
        Contract.loads("")
    assert Contract.loads(json.dumps(minimal())).consumer == "a"


def test_loads_accepts_tab_indented_json():
    assert Contract.loads(json.dumps(minimal(), indent="\t")).consumer == "a"


@pytest.mark.parametrize(
    "data",
    [
        minimal(interactions=[{"request": {"path": "/", "headers": "Accept: json"}, "response": {"status": 200}}]),
        minimal(interactions=[{"request": {"path": "/", "query": ["a"]}, "response": {"status": 200}}]),
        minimal(metadata=[1]),
        minimal(interactions=[{"given": 5, "request": {"path": "/"}, "response": {"status": 200}}]),
        minimal(interactions=[{"given": {"state": "s", "params": [1]}, "request": {"path": "/"},
                               "response": {"status": 200}}]),
    ],
)
def test_wrongly_typed_fields_raise_contract_error(data):
    with pytest.raises(ContractError):
        Contract.from_dict(data)


def test_examples_skip_optional_parameters_without_example():
    request = HttpRequest("GET", "/x", query={"page": {"$regex": r"\d+", "$optional": True}},
                          headers={"X-Trace": {"$type": "string", "$optional": True}})
    assert request.example_query() == {} and request.example_headers() == {}


# ---------------------------------------------------------------------------
# Serialisation and hashing
# ---------------------------------------------------------------------------


def test_round_trip_yaml_json_and_files(contract, tmp_path):
    data = contract.to_dict()
    assert data["contractsentinel"] == 1 and data["metadata"] == {"team": "shop"}
    assert Contract.from_dict(data).to_dict() == data
    assert Contract.loads(contract.to_yaml()).to_dict() == data
    assert Contract.loads(contract.to_json()).to_dict() == data
    yaml_path, json_path = tmp_path / "c.yaml", tmp_path / "c.json"
    contract.dump(yaml_path)
    contract.dump(json_path)
    assert json.loads(json_path.read_text())["consumer"] == "web-shop"
    assert Contract.load(yaml_path).to_dict() == data
    assert Contract.load(json_path).to_dict() == data


def test_to_dict_is_a_deep_copy(contract):
    data = contract.to_dict()
    data["interactions"][0]["response"]["body"]["id"]["$example"] = 99
    assert contract.interactions[0].response.body["id"]["$example"] == 10


def test_to_dict_omits_empty_parts():
    contract = Contract("a", "b", [Interaction("i", "d", HttpRequest("GET", "/"), HttpResponse(204))])
    data = contract.to_dict()
    assert "messages" not in data and "metadata" not in data
    assert data["interactions"][0] == {"id": "i", "description": "d", "request": {"method": "GET", "path": "/"},
                                       "response": {"status": 204}}
    assert MessageInteraction("m", "d", {}).to_dict() == {"id": "m", "description": "d", "payload": {}}
    assert ProviderState("s").to_dict() == "s"
    assert ProviderState("s", {"a": 1}).to_dict() == {"state": "s", "params": {"a": 1}}


def test_content_hash_ignores_metadata_and_key_order(contract):
    same = Contract.from_dict({**contract.to_dict(), "metadata": {"other": True}})
    assert same.content_hash() == contract.content_hash()
    reordered = Contract.from_dict(dict(reversed(list(contract.to_dict().items()))))
    assert reordered.content_hash() == contract.content_hash()
    changed = contract.to_dict()
    changed["interactions"][0]["response"]["status"] = 201
    assert Contract.from_dict(changed).content_hash() != contract.content_hash()
    assert len(contract.content_hash()) == 64


# ---------------------------------------------------------------------------
# Lint
# ---------------------------------------------------------------------------


def test_lint_clean_contract(contract):
    assert contract.lint() == []


def test_lint_reports_problems():
    contract = Contract.from_dict(
        {
            "consumer": "a",
            "provider": "b",
            "interactions": [
                {"id": "m", "request": {"method": "FETCH", "path": "x"}, "response": {"status": 42}},
                {"id": "p", "request": {"path": {"$regex": "/a/\\d+"}, "query": {"q": {"$type": "nope"}},
                                        "headers": {"H": {"$format": "bad"}}, "body": {"$enum": []}},
                 "response": {"status": 200, "headers": {"X": {"$type": "nope"}}, "body": {"$tpye": "x"}}},
            ],
            "messages": [{"id": "msg", "payload": {"$type": "nope"}, "metadata": {"k": {"$type": "nope"}}}],
        }
    )
    problems = contract.lint()
    for fragment in [
        "interaction 'm': unknown HTTP method 'FETCH'",
        "interaction 'm': request path must start with '/'",
        "interaction 'm': response status 42 is not a valid HTTP status",
        "interaction 'p': request.path matcher needs an $example",
        "interaction 'p': request.query:",
        "interaction 'p': request.headers:",
        "interaction 'p': request.body:",
        "interaction 'p': response.headers:",
        "interaction 'p': response.body:",
        "message 'msg': payload:",
        "message 'msg': metadata:",
    ]:
        assert any(fragment in p for p in problems), (fragment, problems)
    assert Contract("a", "b").lint() == ["contract has no interactions or messages"]


def test_lint_text_and_lint_file(tmp_path):
    assert lint_text(YAML) == []
    assert lint_text("consumer: [oops")[0].startswith("not valid YAML/JSON")
    problems = lint_text("consumer: a\nprovider: b\ninteractions:\n  - request: {methd: GET, path: /a}\n"
                         "    response: {status: 200}\n")
    assert any("did you mean 'method'" in p for p in problems)
    assert any("no interactions" in p for p in lint_text("consumer: a\nprovider: b\n"))
    path = tmp_path / "c.yaml"
    path.write_text(YAML, encoding="utf-8")
    assert lint_file(path) == []
    assert lint_file(tmp_path / "missing.yaml")[0].startswith("cannot read")


# ---------------------------------------------------------------------------
# Loading many contracts
# ---------------------------------------------------------------------------


def test_load_contracts_file_and_directory(contract, tmp_path):
    contract.dump(tmp_path / "b.yaml")
    other = Contract.from_dict(minimal())
    other.dump(tmp_path / "a.json")
    (tmp_path / "notes.txt").write_text("ignored")
    loaded = load_contracts(tmp_path)
    assert [c.consumer for c in loaded] == ["a", "web-shop"]  # sorted by file name
    assert load_contracts(tmp_path / "b.yaml")[0].provider == "product-service"


def test_unquoted_yaml_dates_stay_text(tmp_path):
    """YAML reads 2026-01-15 as a date object, which JSON (and so the mock and the broker) cannot send."""
    text = YAML.replace("metadata: {team: shop}", "metadata: {since: 2026-01-15, at: 2026-01-15T09:30:00Z}")
    contract = Contract.loads(text)
    assert contract.metadata == {"since": "2026-01-15", "at": "2026-01-15T09:30:00Z"}
    assert json.loads(contract.to_json())["metadata"] == contract.metadata
    assert Contract.loads(contract.to_yaml()) == contract
