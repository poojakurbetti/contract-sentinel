"""Tests for $ref support in contracts (contractsentinel.refs and the loaders that use it)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from contractsentinel.cli import main as cli_main
from contractsentinel.contract import Contract, ContractError, lint_file, lint_text, load_contracts
from contractsentinel.matchers import match
from contractsentinel.refs import RefError, has_refs, resolve_refs
from contractsentinel.schema import schema_errors

PRODUCT = """
id: {$type: integer, $example: 10}
name: {$type: string, $example: Desk lamp}
price: {$ref: "money.yaml#/definitions/Amount"}
"""

MONEY = """
definitions:
  Amount: {$type: number, $min: 0, $example: 24.99}
  Currency: {$enum: [EUR, USD], $example: EUR}
"""

CONTRACT = """
contractsentinel: 1
consumer: web-shop
provider: product-service
definitions:
  Product: {$ref: "schemas/product.yaml"}
  NotFound:
    error: {$type: string, $example: not found}
  GetTemplate:
    request: {method: GET, path: /products/10}
    response: {status: 200, body: {$ref: "#/definitions/Product"}}
interactions:
  - $ref: "#/definitions/GetTemplate"
    id: get-product
    description: fetch one product
  - id: get-missing
    request: {method: GET, path: /products/999}
    response:
      status: 404
      body: {$ref: "#/definitions/NotFound"}
  - id: list
    request: {method: GET, path: /products}
    response:
      status: 200
      body:
        items: {$eachLike: {$ref: "#/definitions/Product"}}
        currency: {$ref: "schemas/money.yaml#/definitions/Currency", $optional: true}
"""


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    (tmp_path / "schemas").mkdir()
    (tmp_path / "schemas" / "product.yaml").write_text(PRODUCT)
    (tmp_path / "schemas" / "money.yaml").write_text(MONEY)
    (tmp_path / "contracts").mkdir()
    (tmp_path / "contracts" / "web-shop.yaml").write_text(CONTRACT.replace('"schemas/', '"../schemas/'))
    return tmp_path


def test_refs_are_inlined_across_files_and_pointers(project: Path):
    contract = Contract.load(project / "contracts" / "web-shop.yaml")
    get = contract.interaction("get-product")
    assert get.description == "fetch one product"
    assert get.response.body["price"] == {"$type": "number", "$min": 0, "$example": 24.99}
    listing = contract.interaction("list").response.body
    assert listing["items"]["$eachLike"]["name"]["$example"] == "Desk lamp"
    assert listing["currency"] == {"$enum": ["EUR", "USD"], "$example": "EUR", "$optional": True}
    assert match(get.response.body, {"id": 1, "name": "x", "price": 2.5}) == []
    assert match(get.response.body, {"id": 1, "name": "x", "price": -1})  # $min from money.yaml applies


def test_bundled_contract_is_self_contained(project: Path):
    contract = Contract.load(project / "contracts" / "web-shop.yaml")
    text = contract.to_json()
    assert "$ref" not in text and "definitions" not in text
    again = Contract.loads(text)
    assert again.content_hash() == contract.content_hash()
    assert lint_text(contract.to_yaml()) == []


def test_content_hash_changes_when_a_referenced_file_changes(project: Path):
    path = project / "contracts" / "web-shop.yaml"
    before = Contract.load(path).content_hash()
    (project / "schemas" / "money.yaml").write_text(MONEY.replace("$min: 0", "$min: 1"))
    assert Contract.load(path).content_hash() != before


def test_lint_file_and_directory_loading_skip_fragments(project: Path):
    assert lint_file(project / "contracts" / "web-shop.yaml") == []
    (project / "contracts" / "shared.yaml").write_text(MONEY)  # a fragment next to the contract
    contracts = load_contracts(project / "contracts")
    assert [c.consumer for c in contracts] == ["web-shop"]


def test_cli_lint_directory_with_fragment(project: Path, capsys: pytest.CaptureFixture[str]):
    (project / "contracts" / "shared.yaml").write_text(MONEY)
    assert cli_main(["lint", str(project / "contracts")]) == 0
    out = capsys.readouterr().out
    assert "web-shop.yaml" in out and "shared.yaml" not in out


@pytest.mark.parametrize(
    "files, ref, expected",
    [
        ({}, "#/definitions/Nope", "points at nothing"),
        ({}, "missing.yaml", "does not exist"),
        ({}, "https://example.com/schema.yaml", "remote $ref"),
        ({}, "#definitions/X", "JSON pointer"),
        ({"a.yaml": "{$ref: b.yaml}", "b.yaml": "{$ref: a.yaml}"}, "a.yaml", "circular $ref"),
        ({"bad.yaml": "key: [unclosed"}, "bad.yaml", "not valid YAML/JSON"),
    ],
)
def test_bad_refs_give_clear_errors(tmp_path: Path, files, ref, expected):
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    contract = tmp_path / "c.yaml"
    contract.write_text(
        "consumer: a\nprovider: b\ndefinitions: {X: 1}\ninteractions:\n"
        f"  - request: {{path: /x}}\n    response: {{status: 200, body: {{$ref: '{ref}'}}}}\n"
    )
    with pytest.raises(ContractError, match=expected.replace("$", r"\$")):
        Contract.load(contract)
    assert any(expected in p for p in lint_file(contract))


def test_self_reference_in_same_file_is_circular():
    data = {"definitions": {"A": {"x": {"$ref": "#/definitions/A"}}}, "v": {"$ref": "#/definitions/A"}}
    with pytest.raises(RefError, match="circular"):
        resolve_refs(data)


def test_file_ref_without_a_location_is_explained():
    text = "consumer: a\nprovider: b\ninteractions:\n  - request: {path: /x}\n    response: {status: 200, body: {$ref: other.yaml}}\n"
    with pytest.raises(ContractError, match="needs to know where the contract lives"):
        Contract.loads(text)


def test_ref_root_confines_referenced_files(tmp_path: Path):
    inside = tmp_path / "root"
    inside.mkdir()
    (tmp_path / "secret.yaml").write_text("password: hunter2\n")
    text = "consumer: a\nprovider: b\ninteractions:\n  - request: {path: /x}\n    response: {status: 200, body: {$ref: ../secret.yaml}}\n"
    with pytest.raises(ContractError, match="outside the allowed folder"):
        Contract.loads(text, base_dir=inside, ref_root=inside)
    assert Contract.loads(text, base_dir=inside).interactions[0].response.body == {"password": "hunter2"}


def test_siblings_merge_rules():
    data = {
        "definitions": {"Obj": {"a": 1}, "List": [1, 2], "Scalar": "x"},
        "obj": {"$ref": "#/definitions/Obj", "$nullable": True},
        "scalar": {"$ref": "#/definitions/Scalar", "$optional": True},
    }
    out = resolve_refs(data)
    assert out["obj"] == {"$fields": {"a": 1}, "$nullable": True}
    assert out["scalar"] == {"$equals": "x", "$optional": True}
    with pytest.raises(RefError, match="points at a list"):
        resolve_refs({"definitions": {"L": [1]}, "v": {"$ref": "#/definitions/L", "$optional": True}})
    with pytest.raises(RefError, match="cannot be merged"):
        resolve_refs({"definitions": {"S": {"$type": "string"}}, "v": {"$ref": "#/definitions/S", "plain": 1}})
    with pytest.raises(RefError, match="non-empty string"):
        resolve_refs({"v": {"$ref": 5}})


def test_json_pointer_escapes_and_list_indexes():
    data = {"definitions": {"a/b": {"x~y": [10, 20]}}, "v": {"$ref": "#/definitions/a~1b/x~0y/1"}}
    assert resolve_refs(data)["v"] == 20
    assert has_refs(data) and not has_refs({"a": [1, {"b": 2}]})


def test_json_schema_accepts_refs_and_definitions():
    import yaml

    assert schema_errors(yaml.safe_load(CONTRACT)) == []


def test_schema_errors_stay_precise_for_interactions():
    data = {"consumer": "a", "provider": "b", "interactions": [{"request": {"methd": "GET", "path": "/"}, "response": {"status": 200}}]}
    assert any("'methd' was unexpected" in p for p in schema_errors(data))


def test_mcp_lint_contract_resolves_refs_inside_root(project: Path, monkeypatch: pytest.MonkeyPatch):
    from mcp import Client

    from contractsentinel.mcp_server import create_server

    monkeypatch.setenv("CONTRACTSENTINEL_ROOT", str(project))
    good = CONTRACT  # refs like "schemas/product.yaml" are relative to the root
    bad = CONTRACT.replace('"schemas/product.yaml"', '"../outside.yaml"')

    async def call(text: str):
        async with Client(create_server()) as client:
            result = await client.call_tool("lint_contract", {"contract": text})
            return result

    ok = asyncio.run(call(good))
    data = ok.structured_content or json.loads(ok.content[0].text)
    assert data["ok"] is True, data
    refused = asyncio.run(call(bad))
    text = refused.content[0].text
    assert "outside the allowed folder" in text


def test_mock_server_serves_a_contract_with_refs(project: Path):
    import httpx

    from contractsentinel.mock_server import MockServer

    with MockServer(project / "contracts" / "web-shop.yaml") as mock:
        body = httpx.get(mock.url + "/products/10").json()
    assert body == {"id": 10, "name": "Desk lamp", "price": 24.99}


def test_literal_dollar_ref_keys_and_example_values_are_not_resolved():
    contract = Contract.from_dict(
        {
            "consumer": "a",
            "provider": "b",
            "definitions": {"Id": {"$type": "integer", "$example": 1}},
            "interactions": [
                {
                    "request": {"path": "/schema"},
                    "response": {
                        "status": 200,
                        "body": {
                            "$fields": {
                                "$ref": {"$type": "string", "$example": "#/definitions/Product"},  # a real JSON key
                                "id": {"$ref": "#/definitions/Id"},  # a real reference
                            }
                        },
                    },
                },
                {
                    "request": {"path": "/raw"},
                    "response": {"status": 200, "body": {"$equals": {"$ref": "other.yaml"}}},
                },
                {
                    "request": {"path": "/like"},
                    "response": {"status": 200, "body": {"$like": {"$ref": "x"}, "$example": {"$ref": "x"}}},
                },
            ],
        }
    )
    fields = contract.interactions[0].response.body["$fields"]
    assert fields["$ref"] == {"$type": "string", "$example": "#/definitions/Product"}
    assert fields["id"] == {"$type": "integer", "$example": 1}
    assert contract.interactions[1].response.body == {"$equals": {"$ref": "other.yaml"}}
    assert contract.interactions[2].response.body["$like"] == {"$ref": "x"}
    assert match(contract.interactions[0].response.body, {"$ref": "#/x", "id": 5}) == []


def test_has_refs_ignores_literal_data():
    assert not has_refs({"$equals": {"$ref": "x"}})
    assert not has_refs({"$fields": {"$ref": {"$type": "string"}}})
    assert has_refs({"$fields": {"id": {"$ref": "#/definitions/Id"}}})
