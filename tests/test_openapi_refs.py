"""OpenAPI documents split across several files ($ref to other files)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from contractsentinel.cli import main as cli_main
from contractsentinel.contract import Contract
from contractsentinel.diff import analyse
from contractsentinel.openapi import (
    BUNDLE_KEY,
    OpenAPI,
    OpenAPIError,
    check_compatibility,
    contract_from_openapi,
    load_spec,
)

MAIN = """
openapi: 3.0.3
info: {title: product-service, version: "1"}
paths:
  /products/{id}:
    parameters:
      - $ref: "parameters.yaml#/ProductId"
    get:
      operationId: getProduct
      responses:
        "200":
          description: a product
          content:
            application/json:
              schema: {$ref: "schemas/product.yaml"}
        "404":
          $ref: "#/components/responses/NotFound"
components:
  responses:
    NotFound:
      description: not found
      content:
        application/json:
          schema:
            type: object
            required: [error]
            properties: {error: {type: string}}
"""

PRODUCT = """
type: object
required: [id, name, price, category]
properties:
  id: {type: integer}
  name: {type: string}
  price: {$ref: "../../common.yaml#/components/schemas/Money"}
  category: {$ref: "category.yaml"}
"""

CATEGORY = """
type: object
required: [name]
properties:
  name: {type: string}
  children:
    type: array
    items: {$ref: "category.yaml"}
"""

COMMON = """
components:
  schemas:
    Money: {type: number, minimum: 0}
"""

PARAMETERS = """
ProductId: {name: id, in: path, required: true, schema: {type: integer}, example: 10}
"""

CONTRACT = """
consumer: web-shop
provider: product-service
interactions:
  - id: get-product
    request: {method: GET, path: /products/10}
    response:
      status: 200
      body:
        id: {$type: integer, $example: 10}
        price: {$type: number, $min: 0, $example: 24.99}
        category: {name: {$type: string, $example: lighting}}
"""


@pytest.fixture()
def spec_dir(tmp_path: Path) -> Path:
    (tmp_path / "api" / "schemas").mkdir(parents=True)
    (tmp_path / "api" / "openapi.yaml").write_text(MAIN)
    (tmp_path / "api" / "parameters.yaml").write_text(PARAMETERS)
    (tmp_path / "api" / "schemas" / "product.yaml").write_text(PRODUCT)
    (tmp_path / "api" / "schemas" / "category.yaml").write_text(CATEGORY)
    (tmp_path / "common.yaml").write_text(COMMON)
    (tmp_path / "contract.yaml").write_text(CONTRACT)
    return tmp_path


def test_split_spec_is_bundled_into_one_document(spec_dir: Path):
    spec = load_spec(spec_dir / "api" / "openapi.yaml")
    assert BUNDLE_KEY in spec
    text = json.dumps(spec)
    assert ".yaml" not in text.replace("openapi.yaml", "")  # no file references left
    api = OpenAPI(spec)
    op = api.find_operation("GET", "/products/10")
    assert op is not None
    schema = api.json_schema(api.response_schema(op, 200))
    import jsonschema

    good = {"id": 1, "name": "lamp", "price": 2.5, "category": {"name": "a", "children": [{"name": "b"}]}}
    jsonschema.validate(good, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**good, "price": -1}, schema)  # Money.minimum from common.yaml applies


def test_same_target_is_bundled_once_and_recursion_survives(spec_dir: Path):
    spec = load_spec(str(spec_dir / "api" / "openapi.yaml"))  # a path given as a string works too
    keys = [k for k in spec[BUNDLE_KEY] if k.startswith("category")]
    assert len(keys) == 1, keys
    category = spec[BUNDLE_KEY][keys[0]]
    assert category["properties"]["children"]["items"]["$ref"] == f"#/{BUNDLE_KEY}/{keys[0]}"


def test_compatibility_generation_and_diff_work_on_split_specs(spec_dir: Path):
    contract = Contract.load(spec_dir / "contract.yaml")
    spec = load_spec(spec_dir / "api" / "openapi.yaml")
    report = check_compatibility(contract, spec)
    assert report.compatible, report.to_text()
    generated = contract_from_openapi(spec, "gen", "product-service")
    assert generated.lint() == []
    (spec_dir / "common.yaml").write_text(COMMON.replace("type: number", "type: string"))
    changed = load_spec(spec_dir / "api" / "openapi.yaml")
    diff = analyse(spec, changed, [contract])
    assert not diff.ok and diff.blocking


def test_cli_openapi_check_with_split_spec(spec_dir: Path, capsys: pytest.CaptureFixture[str]):
    code = cli_main(["openapi", "check", str(spec_dir / "contract.yaml"), str(spec_dir / "api" / "openapi.yaml")])
    assert code == 0, capsys.readouterr().out


@pytest.mark.parametrize(
    "ref, expected",
    [
        ("missing.yaml", "cannot read"),
        ("https://example.com/s.yaml", "remote $ref"),
        ("../../common.yaml#/components/schemas/Nope", "points at nothing"),
    ],
)
def test_bad_external_refs(spec_dir: Path, ref: str, expected: str):
    (spec_dir / "api" / "schemas" / "product.yaml").write_text(PRODUCT.replace("category.yaml", ref))
    with pytest.raises(OpenAPIError, match=expected.replace("$", r"\$")):
        load_spec(spec_dir / "api" / "openapi.yaml")


def test_text_with_external_refs_explains_how_to_load_it():
    with pytest.raises(OpenAPIError, match="load it from its file path"):
        load_spec(MAIN)


def test_ref_root_confines_files(spec_dir: Path):
    with pytest.raises(OpenAPIError, match="outside the allowed folder"):
        load_spec(spec_dir / "api" / "openapi.yaml", ref_root=spec_dir / "api")
    assert BUNDLE_KEY in load_spec(spec_dir / "api" / "openapi.yaml", ref_root=spec_dir)


def test_mcp_tools_bundle_split_specs_inside_root_only(spec_dir: Path, monkeypatch: pytest.MonkeyPatch):
    from mcp import Client

    from contractsentinel.mcp_server import create_server

    async def check(root: Path):
        monkeypatch.setenv("CONTRACTSENTINEL_ROOT", str(root))
        async with Client(create_server()) as client:
            return await client.call_tool(
                "check_openapi_compatibility",
                {"contract": CONTRACT, "openapi_path": "openapi.yaml" if root.name == "api" else "api/openapi.yaml"},
            )

    ok = asyncio.run(check(spec_dir))
    data = ok.structured_content or json.loads(ok.content[0].text)
    assert data["compatible"] is True, data
    refused = asyncio.run(check(spec_dir / "api"))  # common.yaml lives outside this root
    assert refused.is_error and "outside the allowed folder" in refused.content[0].text
