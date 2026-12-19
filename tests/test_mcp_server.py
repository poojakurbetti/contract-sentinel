"""The MCP server: tools, resource and prompt, in-process and over a real stdio connection."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import Client, StdioServerParameters

from contractsentinel.mcp_server import MATCHERS_REFERENCE, _failure_digest, create_server

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_DIR = REPO_ROOT / "examples" / "demo"
CONTRACT = DEMO_DIR / "contracts" / "web-shop--product-service.yaml"
SPEC_V1 = DEMO_DIR / "openapi" / "product-service.v1.yaml"
SPEC_V2 = DEMO_DIR / "openapi" / "product-service.v2.yaml"
CONTRACT_TEXT = CONTRACT.read_text(encoding="utf-8")
V1_TEXT = SPEC_V1.read_text(encoding="utf-8")
V2_TEXT = SPEC_V2.read_text(encoding="utf-8")

EXPECTED_TOOLS = {
    "lint_contract",
    "verify_provider",
    "check_openapi_compatibility",
    "check_openapi_drift",
    "diff_openapi",
    "generate_contract_from_openapi",
    "can_i_deploy",
    "import_pact",
    "export_pact",
    "record_contract_from_har",
}


def call(name: str, args: dict[str, Any]) -> Any:
    """Call one tool in-process; return the CallToolResult."""

    async def go() -> Any:
        async with Client(create_server()) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


def ok(name: str, args: dict[str, Any]) -> dict[str, Any]:
    result = call(name, args)
    assert not result.is_error, result.content[0].text
    assert result.structured_content is not None
    assert json.loads(result.content[0].text) == result.structured_content
    return result.structured_content


def error(name: str, args: dict[str, Any]) -> str:
    result = call(name, args)
    assert result.is_error
    return result.content[0].text


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make tmp_path the folder the server may read files from."""
    monkeypatch.setenv("CONTRACTSENTINEL_ROOT", str(tmp_path))
    return tmp_path


def test_lists_tools_resource_and_prompt() -> None:
    async def go() -> tuple[Any, Any, Any, Any, Any]:
        async with Client(create_server()) as client:
            tools = await client.list_tools()
            resources = await client.list_resources()
            matchers = await client.read_resource("contractsentinel://matchers")
            prompts = await client.list_prompts()
            prompt = await client.get_prompt("review_contract_failure", {"report_json": "not json"})
            return tools, resources, matchers, prompts, prompt

    tools, resources, matchers, prompts, prompt = asyncio.run(go())
    assert {tool.name for tool in tools.tools} >= EXPECTED_TOOLS
    assert all(tool.description for tool in tools.tools)
    assert "contractsentinel://matchers" in [str(r.uri) for r in resources.resources]
    assert matchers.contents[0].text == MATCHERS_REFERENCE and "$optional" in MATCHERS_REFERENCE
    assert [p.name for p in prompts.prompts] == ["review_contract_failure"]
    assert "Report:\nnot json" in prompt.messages[0].content.text


def test_lint_contract() -> None:
    clean = ok("lint_contract", {"contract": CONTRACT_TEXT})
    assert clean["ok"] is True and clean["consumer"] == "web-shop"
    assert "get-product" in clean["interactions"] and clean["messages"] == ["product-price-changed"]

    typo = ok("lint_contract", {"contract": CONTRACT_TEXT.replace("method: POST", "methd: POST")})
    assert typo["ok"] is False and "did you mean" in typo["error"]

    broken = ok(
        "lint_contract", {"contract": CONTRACT_TEXT.replace("$min: 0, $example: 24.99", "$min: 0, $example: -1")}
    )
    assert broken["ok"] is False and any("$example" in p for p in broken["problems"])


def test_paths_are_confined_to_the_root(root: Path) -> None:
    (root / "contracts").mkdir()
    (root / "contracts" / "c.yaml").write_text(CONTRACT_TEXT, encoding="utf-8")
    assert ok("lint_contract", {"contract_path": "contracts/c.yaml"})["ok"] is True
    assert "outside the allowed folder" in error("lint_contract", {"contract_path": str(CONTRACT)})
    assert "outside the allowed folder" in error("lint_contract", {"contract_path": "../../etc/passwd"})
    assert "no such file" in error("lint_contract", {"contract_path": "missing.yaml"})
    assert "pass the contract as text" in error("lint_contract", {})
    (root / "binary.yaml").write_bytes(b"\xff\xfe\x00bad")
    assert "cannot read" in error("lint_contract", {"contract_path": "binary.yaml"})


def test_verify_provider(provider_v1: str, provider_v2: str) -> None:
    hooks = lambda url: {"state_url": f"{url}/_contract/state", "message_url": f"{url}/_contract/messages"}  # noqa: E731
    passed = ok("verify_provider", {"contract": CONTRACT_TEXT, "base_url": provider_v1, **hooks(provider_v1)})
    assert passed["passed"] is True and passed["preflight"] == []

    failed = ok(
        "verify_provider",
        {"contract": CONTRACT_TEXT, "base_url": provider_v2, "headers": {"X-Trace": "mcp"}, **hooks(provider_v2)},
    )
    assert failed["passed"] is False
    assert "$.body.price" in [m["path"] for r in failed["results"] for m in r["mismatches"]]

    assert "http://" in error("verify_provider", {"contract": CONTRACT_TEXT, "base_url": "localhost:8000"})
    assert "not a valid ContractSentinel contract" in error(
        "verify_provider", {"contract": "consumer: x", "base_url": provider_v1}
    )


def test_openapi_tools(provider_v1: str, provider_v2: str) -> None:
    assert ok("check_openapi_compatibility", {"contract": CONTRACT_TEXT, "openapi": V1_TEXT})["compatible"] is True
    v2 = ok("check_openapi_compatibility", {"contract": CONTRACT_TEXT, "openapi": V2_TEXT})
    assert v2["compatible"] is False and v2["findings"]
    assert "OpenAPI" in error("check_openapi_compatibility", {"contract": CONTRACT_TEXT, "openapi": "hello: world"})

    assert ok("check_openapi_drift", {"openapi": V1_TEXT, "base_url": provider_v1})["ok"] is True
    assert ok("check_openapi_drift", {"openapi": V1_TEXT, "base_url": provider_v2})["ok"] is False

    generated = ok(
        "generate_contract_from_openapi",
        {"openapi": V1_TEXT, "consumer": "web-shop", "provider": "product-service", "operation_ids": ["getProduct"]},
    )
    assert "contractsentinel: 1" in generated["contract_yaml"] and generated["interactions"]


def test_diff_openapi(root: Path) -> None:
    (root / "web-shop.yaml").write_text(CONTRACT_TEXT, encoding="utf-8")
    report = ok("diff_openapi", {"old_openapi": V1_TEXT, "new_openapi": V2_TEXT, "contracts": [CONTRACT_TEXT]})
    assert report["ok"] is False and report["blocking"]
    by_path = ok("diff_openapi", {"old_openapi": V1_TEXT, "new_openapi": V2_TEXT, "contract_paths": ["web-shop.yaml"]})
    assert by_path["ok"] is False
    assert ok("diff_openapi", {"old_openapi": V1_TEXT, "new_openapi": V1_TEXT})["ok"] is True


def test_can_i_deploy(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contractsentinel.broker import BrokerStore
    from contractsentinel.contract import Contract

    with BrokerStore(root / "broker.db") as store:
        store.publish_contract(Contract.loads(CONTRACT_TEXT), "1.0.0", branch="main")
        store.record_deployment("product-service", "1.0.0", "production")

    decision = ok(
        "can_i_deploy",
        {"pacticipant": "web-shop", "version": "1.0.0", "environment": "production", "broker": "broker.db"},
    )
    assert decision["ok"] is False  # never verified and no OpenAPI published

    monkeypatch.setenv("CONTRACTSENTINEL_BROKER", "broker.db")
    default = ok("can_i_deploy", {"pacticipant": "web-shop", "version": "1.0.0", "environment": "staging"})
    assert default["ok"] is True  # nothing deployed to staging yet

    assert "no broker database" in error(
        "can_i_deploy", {"pacticipant": "a", "version": "1", "environment": "e", "broker": "missing.db"}
    )
    assert "outside the allowed folder" in error(
        "can_i_deploy", {"pacticipant": "a", "version": "1", "environment": "e", "broker": "/tmp/elsewhere.db"}
    )


def test_can_i_deploy_remote_broker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contractsentinel._server import BackgroundServer
    from contractsentinel.broker import BrokerStore, create_broker_app

    with BrokerStore(tmp_path / "remote.db") as store, BackgroundServer(create_broker_app(store)) as server:
        args = {"pacticipant": "web-shop", "version": "1.0.0", "environment": "production"}
        assert ok("can_i_deploy", {**args, "broker": server.url})["ok"] is False  # unknown version
        monkeypatch.setenv("CONTRACTSENTINEL_BROKER", server.url)
        assert ok("can_i_deploy", args)["ok"] is False


def test_pact_round_trip() -> None:
    exported = ok("export_pact", {"contract": CONTRACT_TEXT})
    assert exported["pact"]["consumer"]["name"] == "web-shop"
    assert any("optional" in w.lower() for w in exported["warnings"])

    imported = ok("import_pact", {"pact_json": json.dumps(exported["pact"])})
    assert "consumer: web-shop" in imported["contract_yaml"] and imported["interactions"]

    assert "not valid JSON" in error("import_pact", {"pact_json": "{nope"})
    assert "Pact" in error("import_pact", {"pact_json": "[1, 2]"})
    assert "spec_version" in error("export_pact", {"contract": CONTRACT_TEXT, "spec_version": "4"})


def test_record_contract_from_har(root: Path, har_file: Path) -> None:
    har_text = har_file.read_text(encoding="utf-8")
    recorded = ok("record_contract_from_har", {"har_json": har_text, "consumer": "web-shop", "provider": "products"})
    assert "consumer: web-shop" in recorded["contract_yaml"] and recorded["interactions"]
    assert "$optional" in recorded["contract_yaml"]  # description appears in only one response

    (root / "traffic.har").write_text(har_text, encoding="utf-8")
    assert ok("record_contract_from_har", {"har_path": "traffic.har"})["interactions"]
    assert "HAR" in error("record_contract_from_har", {"har_json": '{"log": {}}'})


def test_failure_digest_handles_every_report_kind() -> None:
    lines = _failure_digest(
        {
            "results": [
                {
                    "interaction_id": "get-product",
                    "passed": False,
                    "error": "boom",
                    "mismatches": [
                        {"path": "$.body.price", "message": "missing", "expected": "number", "actual": None}
                    ],
                },
                {"interaction_id": "fine", "passed": True},
            ],
            "findings": [{"severity": "error", "method": "GET", "path": "/products", "message": "drift"}],
            "blocking": [
                {
                    "change": {"method": "GET", "path": "/products/{id}", "field": "$.price", "message": "removed"},
                    "affected": [{"consumer": "web-shop", "interaction_id": "get-product"}],
                }
            ],
            "rows": [
                {
                    "consumer": "web-shop",
                    "consumer_version": "1",
                    "provider": "p",
                    "provider_version": "2",
                    "ok": False,
                    "reason": "verification failed",
                }
            ],
            "problems": ["lint problem"],
        }
    )
    text = "\n".join(lines)
    for needle in (
        "get-product",
        "boom",
        "$.body.price",
        "drift",
        "web-shop/get-product",
        "verification failed",
        "lint problem",
    ):
        assert needle in text
    assert "fine" not in text
    assert _failure_digest([1, 2]) == []
    many = _failure_digest({"problems": [f"p{i}" for i in range(50)]}, limit=5)
    assert len(many) == 6 and "45 more" in many[-1]


def test_review_prompt_with_a_real_report(provider_v2: str) -> None:
    report = ok(
        "verify_provider",
        {
            "contract": CONTRACT_TEXT,
            "base_url": provider_v2,
            "state_url": f"{provider_v2}/_contract/state",
            "message_url": f"{provider_v2}/_contract/messages",
        },
    )

    async def go() -> Any:
        async with Client(create_server()) as client:
            return await client.get_prompt("review_contract_failure", {"report_json": json.dumps(report)})

    text = asyncio.run(go()).messages[0].content.text
    assert "Failures found in the report" in text and "$.body.price" in text and "$optional" in text


def test_stdio_round_trip() -> None:
    env = {
        "PYTHONPATH": os.pathsep.join([str(REPO_ROOT / "src"), os.environ.get("PYTHONPATH", "")]),
        "CONTRACTSENTINEL_ROOT": str(REPO_ROOT),
    }
    params = StdioServerParameters(command=sys.executable, args=["-m", "contractsentinel", "mcp"], env=env, cwd=REPO_ROOT)

    async def go() -> tuple[Any, Any, Any]:
        async with Client(params) as client:
            tools = await client.list_tools()
            lint = await client.call_tool("lint_contract", {"contract_path": str(CONTRACT.relative_to(REPO_ROOT))})
            compat = await client.call_tool(
                "check_openapi_compatibility", {"contract": CONTRACT_TEXT, "openapi": V1_TEXT}
            )
            return tools, lint, compat

    tools, lint, compat = asyncio.run(go())
    assert {tool.name for tool in tools.tools} >= EXPECTED_TOOLS
    assert not lint.is_error and lint.structured_content["ok"] is True
    assert not compat.is_error and compat.structured_content["compatible"] is True
