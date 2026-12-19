"""Tests for the consumer-side mock server (contractsentinel.mock_server)."""

from __future__ import annotations

import threading

import httpx
import pytest
from starlette.testclient import TestClient

from contractsentinel.contract import Contract
from contractsentinel.mock_server import MockLedger, MockReport, MockServer, create_mock_app

PRODUCT = {"id": {"$type": "integer", "$example": 10}, "name": {"$type": "string", "$example": "Desk lamp"}}

CONTRACT = {
    "consumer": "web-shop",
    "provider": "product-service",
    "interactions": [
        {
            "id": "get-product",
            "given": [{"state": "product exists", "params": {"id": 10}}],
            "request": {"method": "GET", "path": {"$regex": "^/products/[0-9]+$", "$example": "/products/10"}},
            "response": {"status": 200, "headers": {"Content-Type": "application/json"}, "body": PRODUCT},
        },
        {
            "id": "get-missing-product",
            "request": {"method": "GET", "path": "/products/999"},
            "response": {"status": 404, "body": {"error": "not found"}},
        },
        {
            "id": "list-products",
            "request": {"method": "GET", "path": "/products", "query": {"category": "lamps"}},
            "response": {"status": 200, "body": {"$eachLike": PRODUCT}},
        },
        {
            "id": "create-product",
            "request": {
                "method": "POST",
                "path": "/products",
                "headers": {"Content-Type": "application/json"},
                "body": {"name": {"$type": "string", "$example": "Desk lamp"}},
            },
            "response": {"status": 201, "body": PRODUCT},
        },
    ],
}


@pytest.fixture
def contract() -> Contract:
    return Contract.from_dict(CONTRACT)


@pytest.fixture
def client(contract):
    app = create_mock_app(contract)
    with TestClient(app) as test_client:
        test_client.mock_app = app
        yield test_client


# -- serving examples ----------------------------------------------------------


def test_serves_examples_with_status_and_headers(client):
    response = client.get("/products/10")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"id": 10, "name": "Desk lamp"}


def test_eachlike_body_and_default_json_content_type(client):
    response = client.get("/products", params={"category": "lamps"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == [{"id": 10, "name": "Desk lamp"}]


def test_request_body_is_matched(client):
    assert client.post("/products", json={"name": "Chair"}).status_code == 201
    bad = client.post("/products", json={"name": 7})
    assert bad.status_code == 500
    mismatches = bad.json()["closest"]["mismatches"]
    assert mismatches[0]["path"] == "$.body.name"


def test_literal_path_beats_matcher_path_without_states(client):
    """The regex interaction comes first in the file, yet /products/999 must get the 404."""
    response = client.get("/products/999")
    assert response.status_code == 404
    assert response.json() == {"error": "not found"}
    assert client.get("/products/5").status_code == 200


def test_literal_path_beats_matcher_path_when_neither_has_states():
    data = {**CONTRACT, "interactions": [{**CONTRACT["interactions"][0], "given": []}, CONTRACT["interactions"][1]]}
    with TestClient(create_mock_app(Contract.from_dict(data))) as client:
        assert client.get("/products/999").status_code == 404
        assert client.get("/products/10").status_code == 200


def test_no_match_returns_500_with_closest_and_is_recorded(client):
    response = client.get("/products", params={"category": "desks"})
    assert response.status_code == 500
    data = response.json()
    assert data["error"] == "no interaction matched"
    assert data["request"]["method"] == "GET" and data["request"]["query"] == {"category": ["desks"]}
    assert data["closest"]["id"] == "list-products"
    assert data["closest"]["mismatches"][0]["path"] == "$.query.category"
    report = client.mock_app.report()
    assert len(report.unmatched) == 1 and not report.ok


def test_closest_prefers_same_method_and_path(client):
    data = client.delete("/products").json()
    assert data["closest"]["id"] in {"list-products", "create-product"}
    assert data["closest"]["mismatches"][0]["path"] == "$.method"


def test_malformed_and_non_json_bodies_never_crash(client):
    response = client.post("/products", content=b"{not json", headers={"Content-Type": "application/json"})
    assert response.status_code == 500
    data = response.json()
    assert data["request"]["body"] == "{not json"
    assert data["closest"]["mismatches"][0]["rule"] == "json"
    binary = client.post("/products", content=b"\xff\xfe\x00", headers={"Content-Type": "application/octet-stream"})
    assert binary.status_code == 500


def test_text_and_empty_bodies():
    contract = Contract.from_dict(
        {
            "consumer": "a",
            "provider": "b",
            "interactions": [
                {"id": "text", "request": {"path": "/text"},
                 "response": {"status": 200, "headers": {"Content-Type": "text/plain"}, "body": "hello"}},
                {"id": "json-declared", "request": {"path": "/json"},
                 "response": {"status": 200, "headers": {"Content-Type": "application/hal+json"}, "body": "s"}},
                {"id": "empty", "request": {"method": "DELETE", "path": "/x"},
                 "response": {"status": 204, "headers": {"X-Opt": {"$type": "string", "$optional": True},
                                                         "X-Cached": True}}},
            ],
        }
    )
    with TestClient(create_mock_app(contract)) as client:
        text = client.get("/text")
        assert text.text == "hello" and text.headers["content-type"].startswith("text/plain")
        assert client.get("/json").json() == "s"
        empty = client.delete("/x")
        assert empty.status_code == 204 and empty.content == b"" and "x-opt" not in empty.headers
        assert empty.headers["x-cached"] == "true"


# -- provider states -----------------------------------------------------------

STATEFUL = {
    "consumer": "a",
    "provider": "b",
    "interactions": [
        {"id": "has-items", "given": ["items exist"], "request": {"path": "/items"},
         "response": {"status": 200, "body": [1]}},
        {"id": "no-items", "given": ["no items"], "request": {"path": "/items"},
         "response": {"status": 200, "body": []}},
    ],
}


def test_states_disambiguate_via_admin_endpoint_and_header():
    app = create_mock_app(Contract.from_dict(STATEFUL))
    with TestClient(app) as client:
        assert client.get("/items").json() == [1]  # no active state: file order
        assert client.post("/__contractsentinel/state", json={"states": ["no items"]}).json() == {"states": ["no items"]}
        assert client.get("/__contractsentinel/state").json() == {"states": ["no items"]}
        assert client.get("/items").json() == []
        # the header overrides the active states for one request
        assert client.get("/items", headers={"X-ContractSentinel-State": "items exist; other"}).json() == [1]
        assert client.get("/items").json() == []
        assert client.post("/__contractsentinel/state", json={"state": "items exist"}).json() == {"states": ["items exist"]}
        assert client.get("/items").json() == [1]


def test_states_rank_before_path_specificity():
    contract = Contract.from_dict(
        {
            "consumer": "a",
            "provider": "b",
            "interactions": [
                {"id": "literal", "given": ["x"], "request": {"path": "/p/1"}, "response": {"status": 200}},
                {"id": "regex", "given": ["y"], "request": {"path": {"$regex": "/p/\\d+", "$example": "/p/1"}},
                 "response": {"status": 201}},
                {"id": "specific", "given": ["y"],
                 "request": {"path": {"$regex": "/p/\\d+", "$example": "/p/1"}, "headers": {"Accept": "text/csv"}},
                 "response": {"status": 202}},
            ],
        }
    )
    with TestClient(create_mock_app(contract)) as client:
        assert client.get("/p/1").status_code == 200  # no state: literal path wins
        assert client.get("/p/1", headers={"X-ContractSentinel-State": "y"}).status_code == 201
        csv = client.get("/p/1", headers={"X-ContractSentinel-State": "y", "Accept": "text/csv"})
        assert csv.status_code == 202  # more specific request wins among the active ones


def test_admin_state_rejects_bad_input():
    with TestClient(create_mock_app(Contract.from_dict(STATEFUL))) as client:
        assert client.post("/__contractsentinel/state", content=b"nope").status_code == 400
        assert client.post("/__contractsentinel/state", json={"states": [1, 2]}).status_code == 400
        assert client.post("/__contractsentinel/state", json=["a"]).json() == {"states": ["a"]}


# -- admin endpoints -----------------------------------------------------------


def test_admin_report_reset_interactions_health(client):
    client.get("/products/10")
    client.get("/nowhere")
    report = client.get("/__contractsentinel/report").json()
    assert report["used"] == ["get-product"]
    assert report["unused"] == ["get-missing-product", "list-products", "create-product"]
    assert len(report["unmatched"]) == 1 and report["ok"] is False

    listing = client.get("/__contractsentinel/interactions").json()["interactions"]
    assert [i["id"] for i in listing] == ["get-product", "get-missing-product", "list-products", "create-product"]
    assert listing[0]["path"] == "/products/10" and listing[0]["given"] == [{"state": "product exists", "params": {"id": 10}}]

    assert client.get("/__contractsentinel/health").json() == {"status": "ok", "interactions": 4}
    assert client.post("/__contractsentinel/reset").json() == {"ok": True}
    report = client.get("/__contractsentinel/report").json()
    assert report["used"] == [] and report["unmatched"] == []


def test_unknown_admin_endpoint_lists_the_real_ones(client):
    response = client.get("/__contractsentinel/nope")
    assert response.status_code == 404
    assert "GET /__contractsentinel/report" in response.json()["endpoints"]
    assert client.get("/__contractsentinel").status_code == 404


# -- CORS ----------------------------------------------------------------------


def test_cors_preflight_and_headers(contract):
    with TestClient(create_mock_app(contract, cors=True)) as client:
        preflight = client.options(
            "/products",
            headers={"Origin": "http://localhost:3000", "Access-Control-Request-Method": "POST",
                     "Access-Control-Request-Headers": "content-type"},
        )
        assert preflight.status_code == 204
        assert preflight.headers["access-control-allow-origin"] == "http://localhost:3000"
        assert preflight.headers["access-control-allow-headers"] == "content-type"
        assert preflight.headers["access-control-allow-credentials"] == "true"
        assert "POST" in preflight.headers["access-control-allow-methods"]
        normal = client.get("/products/10")
        assert normal.headers["access-control-allow-origin"] == "*"
        # preflights are not consumer calls and are not recorded
        assert client.app.report().unmatched == []


def test_cors_single_origin_and_off_by_default(contract):
    with TestClient(create_mock_app(contract, cors="https://shop.example")) as client:
        response = client.get("/products/10", headers={"Origin": "https://evil.example"})
        assert response.headers["access-control-allow-origin"] == "https://shop.example"
    with TestClient(create_mock_app(contract)) as client:
        assert "access-control-allow-origin" not in client.get("/products/10").headers
        preflight = client.options("/products", headers={"Origin": "x", "Access-Control-Request-Method": "GET"})
        assert preflight.status_code == 500  # without CORS, OPTIONS is just an unmatched call


def test_internal_errors_become_500_json(contract, monkeypatch):
    app = create_mock_app(contract)

    async def boom(request):
        raise RuntimeError("kaput")

    monkeypatch.setattr(app, "_serve", boom)
    with TestClient(app) as client:
        response = client.get("/products/10")
    assert response.status_code == 500
    assert "kaput" in response.json()["error"]


# -- multiple contracts, ids and loading ---------------------------------------


def test_multiple_contracts_with_clashing_ids(contract, tmp_path):
    other = Contract.from_dict(
        {"consumer": "web-shop", "provider": "stock-service",
         "interactions": [{"id": "get-product", "request": {"path": "/stock/1"}, "response": {"status": 200}}]}
    )
    app = create_mock_app([contract, other])
    assert app.interaction_ids[0] == "product-service/get-product"
    assert "stock-service/get-product" in app.interaction_ids

    path = tmp_path / "c.yaml"
    contract.dump(path)
    assert create_mock_app(str(path)).interaction_ids[0] == "get-product"
    assert create_mock_app(tmp_path).interaction_ids[0] == "get-product"
    twice = create_mock_app([contract, contract])
    assert len(set(twice.interaction_ids)) == len(twice.interaction_ids)


# -- report and ledger ---------------------------------------------------------


def test_mock_report_text_markdown_and_roundtrip():
    report = MockReport(
        used=["a"],
        unused=["b"],
        unmatched=[
            {
                "request": {"method": "GET", "path": "/x", "query": {"q": ["1"]}},
                "closest": {"id": "a", "mismatches": [{"path": "$.path", "message": "path differs",
                                                       "expected": "/a", "actual": "/x"}]},
            },
            {"request": {"method": "POST", "path": "/y"}, "closest": None},
        ],
    )
    assert not report.ok
    text = report.to_text()
    assert "UNUSED:    b" in text and "UNMATCHED: GET /x?q=1" in text and "closest interaction: a" in text
    assert "$.path: path differs (expected /a, got '/x')" in text
    markdown = report.to_markdown()
    assert "FAIL" in markdown and "`b`" in markdown and "`GET /x?q=1`" in markdown
    assert MockReport.from_dict(report.to_dict()) == report
    ok = MockReport(used=["a"], unused=[], unmatched=[])
    assert ok.ok and "PASS" in ok.to_markdown() and "OK" in ok.to_text()


def test_ledger_is_thread_safe_and_counts():
    ledger = MockLedger()

    def work():
        for _ in range(200):
            ledger.record_match("a", {})
            ledger.record_unmatched({}, None)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert ledger.call_count("a") == 1600 and ledger.used == ["a"]
    assert len(ledger.unmatched) == 1600 and len(ledger.calls) == 3200
    ledger.set_states(["s"])
    ledger.reset()
    assert ledger.active_states == [] and ledger.calls == [] and ledger.call_count("a") == 0


# -- MockServer on a real port -------------------------------------------------


def test_mock_server_real_http_and_assert_all_used(contract):
    with MockServer(contract) as mock:
        assert mock.url.startswith("http://127.0.0.1:") and mock.port > 0
        with httpx.Client(base_url=mock.url) as http:
            assert http.get("/products/10").status_code == 200
            with pytest.raises(AssertionError) as failure:
                mock.assert_all_used()
            message = str(failure.value)
            assert "get-missing-product" in message and "never made this call" in message

            assert http.get("/products/999").status_code == 404
            assert http.get("/products", params={"category": "lamps"}).status_code == 200
            assert http.post("/products", json={"name": "Lamp"}).status_code == 201
            mock.assert_all_used()
            assert mock.ledger.call_count("get-product") == 1

            http.get("/unknown")
            with pytest.raises(AssertionError, match="UNMATCHED: GET /unknown"):
                mock.assert_all_used()
            mock.reset()
            assert mock.report().unused == mock.app.interaction_ids


def test_mock_server_set_states_and_cors():
    with MockServer(Contract.from_dict(STATEFUL), cors=True) as mock:
        mock.set_states(["no items"])
        response = httpx.get(mock.url + "/items")
        assert response.json() == [] and response.headers["access-control-allow-origin"] == "*"
        mock.set_states([])
        assert httpx.get(mock.url + "/items").json() == [1]
