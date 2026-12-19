"""Recorded contracts that tell different answers on the same path apart (200 vs 404)."""

from __future__ import annotations

import httpx
from examples.demo.product_service import create_app
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from contractsentinel._server import BackgroundServer
from contractsentinel.mock_server import MockServer
from contractsentinel.recorder import (
    STATE_HEADER,
    Exchange,
    RecordingProxy,
    build_contract_from_exchanges,
    parse_states,
)
from contractsentinel.verifier import ProviderVerifier


def test_parse_states():
    assert parse_states(None) == ()
    assert parse_states(" a ; b;;a ") == ("a", "b")


def test_recorded_200_and_404_are_told_apart_and_verify_against_the_real_provider():
    with BackgroundServer(create_app("v1")) as provider, BackgroundServer(
        (proxy := RecordingProxy(provider.url, "web-shop", "product-service")).app
    ) as recorder:
        for pid in (10, 11, 999, 12, 998):
            httpx.get(f"{recorder.url}/products/{pid}", headers={"Accept": "application/json"})
        contract = proxy.build_contract()

        ids = [i.id for i in contract.interactions]
        assert ids == ["get-products-id-404", "get-products-id-200"]
        missing = contract.interaction("get-products-id-404")
        assert missing.request.path == {"$regex": "^(?:/products/999|/products/998)$", "$example": "/products/999"}
        assert "recording_warnings" not in contract.metadata

        accept = {"Accept": "application/json"}  # recorded from the client, so the contract expects it
        with MockServer(contract) as mock:
            assert httpx.get(f"{mock.url}/products/999", headers=accept).status_code == 404
            assert httpx.get(f"{mock.url}/products/998", headers=accept).status_code == 404
            assert httpx.get(f"{mock.url}/products/12345", headers=accept).status_code == 200

        report = ProviderVerifier(provider.url).verify(contract)
        assert report.passed, report.to_text()


def _toggle_app(seen_headers: list[dict]) -> Starlette:
    deleted = {"value": False}

    async def item(request: Request) -> JSONResponse:
        seen_headers.append(dict(request.headers))
        if deleted["value"]:
            return JSONResponse({"error": "gone"}, status_code=404)
        return JSONResponse({"id": int(request.path_params["item_id"]), "name": "box"})

    async def delete(request: Request) -> JSONResponse:
        deleted["value"] = True
        return JSONResponse({}, status_code=204)

    return Starlette(routes=[Route("/items/{item_id:int}", item, methods=["GET"]),
                             Route("/admin/delete", delete, methods=["POST"])])


def test_state_header_becomes_given_and_is_not_forwarded():
    seen: list[dict] = []
    with BackgroundServer(_toggle_app(seen)) as provider, BackgroundServer(
        (proxy := RecordingProxy(provider.url, "shop", "items")).app
    ) as recorder:
        httpx.get(f"{recorder.url}/items/1")
        httpx.post(f"{recorder.url}/admin/delete")
        httpx.get(f"{recorder.url}/items/1", headers={"X-ContractSentinel-State": "item 1 is deleted"})
        contract = proxy.build_contract()

    assert all(STATE_HEADER not in {k.lower() for k in headers} for headers in seen), "state header leaked upstream"
    gone = next(i for i in contract.interactions if i.response.status == 404)
    assert [s.name for s in gone.given] == ["item 1 is deleted"]
    assert gone.id == "get-items-id-404-item-1-is-deleted"
    assert "when item 1 is deleted" in gone.description
    assert "recording_warnings" not in contract.metadata

    with MockServer(contract) as mock:
        assert httpx.get(f"{mock.url}/items/1").status_code == 200
        assert httpx.get(f"{mock.url}/items/1", headers={"X-ContractSentinel-State": "item 1 is deleted"}).status_code == 404


def test_same_path_answering_differently_without_state_is_reported():
    exchanges = [
        Exchange("GET", "/items/1", status=200, response_body={"id": 1}),
        Exchange("GET", "/items/2", status=200, response_body={"id": 2}),
        Exchange("GET", "/items/1", status=404, response_body={"error": "gone"}),
    ]
    contract = build_contract_from_exchanges(exchanges, "shop", "items")
    warnings = contract.metadata["recording_warnings"]
    assert len(warnings) == 1 and "GET /items/1 answered 200 and 404" in warnings[0]
    assert "X-ContractSentinel-State" in warnings[0]


def test_har_state_header_is_read(tmp_path):
    from contractsentinel.recorder import record_from_har

    def entry(path: str, status: int, state: str | None = None) -> dict:
        headers = [{"name": "Accept", "value": "application/json"}]
        if state:
            headers.append({"name": "X-ContractSentinel-State", "value": state})
        return {
            "request": {"method": "GET", "url": f"http://api.test{path}", "headers": headers},
            "response": {"status": status, "headers": [], "content": {"mimeType": "application/json", "text": "{}"}},
        }

    har = {"log": {"entries": [entry("/items/1", 200), entry("/items/1", 404, "item 1 is deleted")]}}
    contract = record_from_har(har, "shop", "items")
    gone = next(i for i in contract.interactions if i.response.status == 404)
    assert [s.name for s in gone.given] == ["item 1 is deleted"]
    assert "Accept" in gone.request.headers and not any(k.lower() == STATE_HEADER for k in gone.request.headers)


def test_only_error_responses_keep_the_pattern_when_there_is_no_success():
    exchanges = [
        Exchange("GET", "/items/1", status=404, response_body={"error": "a"}),
        Exchange("GET", "/items/2", status=404, response_body={"error": "b"}),
        Exchange("GET", "/items/3", status=410, response_body={"error": "c"}),
    ]
    contract = build_contract_from_exchanges(exchanges, "shop", "items")
    by_status = {i.response.status: i for i in contract.interactions}
    assert by_status[404].request.path["$regex"] == r"^/items/\d+$"  # most-seen case keeps the pattern
    assert by_status[410].request.path == "/items/3"
    assert [i.response.status for i in contract.interactions] == [410, 404]
