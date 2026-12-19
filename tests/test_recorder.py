"""Tests for recording contracts from traffic (contractsentinel.recorder)."""

from __future__ import annotations

import base64
import gzip
import json
import threading

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from contractsentinel._server import BackgroundServer, free_port
from contractsentinel.contract import Contract, ContractError
from contractsentinel.matchers import MISSING
from contractsentinel.mock_server import MockServer
from contractsentinel.recorder import (
    Exchange,
    RecordingProxy,
    build_contract_from_exchanges,
    path_template,
    record_from_har,
)
from contractsentinel.verifier import ProviderVerifier

UUID = "3fa85f64-5717-4562-b3fc-2c963f66afa6"
PRODUCTS = {
    1: {"id": 1, "name": "Lamp", "price": 9.5, "discount": None, "tags": ["home"]},
    2: {"id": 2, "name": "Desk", "price": 120, "discount": 0.1, "tags": []},
    3: {"id": 3, "name": "Chair", "price": 45.0, "discount": 0.2, "tags": ["office"], "note": "Note: limited"},
}


async def get_product(request: Request) -> Response:
    pid = request.path_params["pid"]
    if pid not in PRODUCTS:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(PRODUCTS[pid])


async def list_products(request: Request) -> Response:
    return JSONResponse(list(PRODUCTS.values()))


async def create_product(request: Request) -> Response:
    data = await request.json()
    return JSONResponse({"id": 4, **data}, status_code=201)


async def order(request: Request) -> Response:
    return JSONResponse({"order": request.path_params["oid"]})


async def cookies(request: Request) -> Response:
    response = PlainTextResponse("ok")
    response.set_cookie("a", "1")
    response.set_cookie("b", "2")
    return response


async def gzipped(request: Request) -> Response:
    body = gzip.compress(json.dumps({"zipped": True}).encode())
    return Response(body, media_type="application/json", headers={"Content-Encoding": "gzip"})


UPSTREAM = Starlette(
    routes=[
        Route("/products", list_products, methods=["GET"]),
        Route("/products", create_product, methods=["POST"]),
        Route("/products/{pid:int}", get_product),
        Route("/orders/{oid}", order),
        Route("/cookies", cookies),
        Route("/gzip", gzipped),
        Route("/", lambda r: JSONResponse({"service": "products"})),
    ]
)


@pytest.fixture(scope="module")
def upstream():
    with BackgroundServer(UPSTREAM) as server:
        yield server.url


@pytest.fixture
def proxy(upstream):
    recorder = RecordingProxy(upstream, "web-shop", "product-service")
    with BackgroundServer(recorder.app) as server:
        recorder.url = server.url
        yield recorder


# ---------------------------------------------------------------------------
# Path templates and contract building
# ---------------------------------------------------------------------------


def test_path_template():
    assert path_template("/products/10") == ("/products/{id}", r"^/products/\d+$")
    assert path_template(f"/orders/{UUID}/items/2")[0] == "/orders/{id}/items/{id}"
    assert path_template(f"/orders/{UUID}")[1] is not None
    assert path_template("/products") == ("/products", None)
    assert path_template("/v1.0/a-b") == ("/v1.0/a-b", None)
    assert path_template("") == ("/", None)


def test_build_contract_infers_optional_nullable_and_templates():
    exchanges = [
        Exchange("GET", f"/products/{pid}", status=200, response_headers={"content-type": "application/json; charset=utf-8"},
                 response_body=PRODUCTS[pid])
        for pid in (1, 2, 3)
    ]
    exchanges.append(Exchange("GET", "/products/9", status=404, response_body={"error": "not found"}))
    contract = build_contract_from_exchanges(exchanges, "web-shop", "product-service")
    # the 404 comes first with its exact path, so the mock can tell it apart from the 200 pattern
    assert [i.id for i in contract.interactions] == ["get-products-id-404", "get-products-id-200"]
    assert contract.interaction("get-products-id-404").request.path == "/products/9"
    ok = contract.interaction("get-products-id-200")
    assert ok.request.path == {"$regex": r"^/products/\d+$", "$example": "/products/1"}
    assert ok.response.headers == {"Content-Type": "application/json"}
    body = ok.response.body
    assert body["discount"]["$nullable"] is True
    assert body["note"]["$optional"] is True
    assert body["note"]["$type"] == "string" and "$format" not in body["note"]  # "Note: ..." is not a URI
    assert body["price"]["$type"] == "number"
    assert body["tags"]["$minItems"] == 0
    assert ok.description == "GET /products/{id} returns 200 (3 samples)"
    assert contract.lint() == []
    # every sample satisfies the inferred contract
    from contractsentinel.matchers import match

    for pid in (1, 2, 3):
        assert match(body, PRODUCTS[pid]) == []


def test_build_contract_query_headers_bodies_and_unique_ids():
    exchanges = [
        Exchange("GET", "/search", query={"q": ["lamp"], "page": ["1"], "tag": ["a", "b"]},
                 request_headers={"accept": "application/json"}, response_body=[]),
        Exchange("GET", "/search", query={"q": ["desk"], "page": ["2"], "tag": ["a", "b"], "sort": ["asc"]},
                 request_headers={"accept": "application/json"}, response_body=[1]),
        Exchange("GET", "/search", query={"q": ["chair"], "page": ["3"], "tag": ["a", "b"]},
                 request_headers={"accept": "text/html"}, response_body=[2]),
        Exchange("POST", "/items", request_headers={"content-type": "application/json"}, request_body={"name": "x"},
                 status=201, response_headers={"content-type": "application/json"}, response_body={"id": 1}),
        Exchange("POST", "/items", request_headers={"content-type": "application/json"}, request_body={"name": "y", "n": 1},
                 status=201, response_headers={"content-type": "text/plain"}, response_body={"id": 2}),
        Exchange("GET", "/", status=200),
        Exchange("GET", "/fixed", query={"mode": ["full"]}, status=200),
    ]
    contract = build_contract_from_exchanges(exchanges, "c", "p")
    search, items, root, fixed = contract.interactions
    assert search.request.query["q"] == {"$type": "string", "$example": "lamp"}
    assert search.request.query["page"] == {"$regex": r"\d+", "$example": "1"}
    assert search.request.query["tag"] == ["a", "b"]
    assert search.request.query["sort"] == {"$type": "string", "$example": "asc", "$optional": True}
    assert search.request.headers == {}  # Accept differs between samples
    assert fixed.request.query == {"mode": "full"}
    assert items.request.headers == {"Content-Type": "application/json"}
    assert items.request.body["n"]["$optional"] is True
    assert items.response.headers == {}  # content types differ
    assert root.id == "get-root-200" and root.response.body is MISSING
    duplicate = build_contract_from_exchanges(
        [Exchange("GET", "/a-b"), Exchange("GET", "/a/b"), Exchange("GET", "/a_b")], "c", "p"
    )
    assert [i.id for i in duplicate.interactions] == ["get-a-b-200", "get-a-b-200-2", "get-a-b-200-3"]


def test_recorded_dollar_keys_stay_literal():
    exchanges = [Exchange("GET", "/doc", response_body={"$schema": "https://x.example/s", "title": "Note: hi"})]
    contract = build_contract_from_exchanges(exchanges, "c", "p")
    body = contract.interactions[0].response.body
    assert "$fields" in body and body["$fields"]["title"]["$type"] == "string"
    assert body["$fields"]["$schema"]["$format"] == "uri"
    from contractsentinel.matchers import match

    assert match(body, {"$schema": "https://y.example", "title": "other"}) == []


def test_uri_inference_keeps_real_uris():
    exchanges = [Exchange("GET", "/links", response_body={"home": "https://a.example", "isbn": "urn:isbn:0451450523",
                                                           "list": [{"u": "Note: x"}], "alt": ["https://b", 1]})]
    body = build_contract_from_exchanges(exchanges, "c", "p").interactions[0].response.body
    assert body["home"]["$format"] == "uri"
    assert body["isbn"] == {"$type": "string", "$example": "urn:isbn:0451450523"}  # only "://" URLs are inferred
    assert body["list"]["$eachLike"]["u"] == {"$type": "string", "$example": "Note: x"}
    assert "$oneOf" in body["alt"]["$eachLike"]


def test_exchange_to_dict():
    exchange = Exchange("GET", "/x", response_body={"a": 1})
    assert exchange.to_dict()["response_body"] == {"a": 1} and "request_body" not in exchange.to_dict()
    assert Exchange("POST", "/x", request_body="hi").to_dict()["request_body"] == "hi"


# ---------------------------------------------------------------------------
# Recording proxy
# ---------------------------------------------------------------------------


def test_proxy_forwards_and_records(proxy):
    with httpx.Client(base_url=proxy.url) as http:
        for pid in (1, 2, 3):
            assert http.get(f"/products/{pid}").json() == PRODUCTS[pid]
        assert http.get("/products/99").status_code == 404
        created = http.post("/products", json={"name": "Shelf", "price": 30})
        assert created.status_code == 201 and created.json()["id"] == 4
        assert http.get("/products", params={"category": "home"}).status_code == 200
        assert http.get(f"/orders/{UUID}").json() == {"order": UUID}

    exchanges = proxy.exchanges
    assert len(exchanges) == 7
    first = exchanges[0]
    assert first.method == "GET" and first.path == "/products/1" and first.status == 200
    assert first.response_body == PRODUCTS[1] and first.request_body is MISSING
    assert exchanges[4].request_body == {"name": "Shelf", "price": 30}
    assert exchanges[5].query == {"category": ["home"]}

    contract = proxy.build_contract()
    assert contract.metadata == {"source": "recorded", "upstream": proxy.upstream}
    ids = [i.id for i in contract.interactions]
    assert ids == ["get-products-id-404", "get-products-id-200", "post-products-201", "get-products-200", "get-orders-id-200"]
    assert contract.interaction("get-orders-id-200").request.path["$regex"].startswith("^/orders/[0-9a-fA-F]{8}")
    assert contract.lint() == []
    reloaded = Contract.loads(contract.to_yaml())
    assert reloaded.to_dict() == contract.to_dict()

    proxy.clear()
    assert proxy.exchanges == []


def test_recorded_contract_verifies_against_the_provider_and_drives_the_mock(proxy, upstream):
    with httpx.Client(base_url=proxy.url) as http:
        http.get("/products/1")
        http.get("/products/3")
        http.post("/products", json={"name": "Shelf"})
    contract = proxy.build_contract()
    report = ProviderVerifier(upstream).verify(contract)
    assert report.passed, report.to_text()
    with MockServer(contract) as mock:
        assert httpx.get(mock.url + "/products/2").status_code == 200
        assert httpx.post(mock.url + "/products", json={"name": "Anything"}).status_code == 201
        mock.assert_all_used()


def test_proxy_keeps_repeated_headers_and_decodes_gzip(proxy):
    with httpx.Client(base_url=proxy.url) as http:
        cookies = http.get("/cookies").headers.get_list("set-cookie")
        assert len(cookies) == 2 and cookies[0].startswith("a=1") and cookies[1].startswith("b=2")
        zipped = http.get("/gzip")
        assert zipped.json() == {"zipped": True}
    assert proxy.exchanges[-1].response_body == {"zipped": True}


def test_proxy_reports_unreachable_upstream_without_recording():
    dead = RecordingProxy(f"http://127.0.0.1:{free_port()}", "c", "p")
    with BackgroundServer(dead.app) as server:
        response = httpx.get(server.url + "/anything")
    assert response.status_code == 502 and "upstream not reachable" in response.json()["error"]
    assert dead.exchanges == []


def test_proxy_reports_upstream_timeout(upstream, monkeypatch):
    slow = RecordingProxy(upstream, "c", "p", timeout=0.5)

    async def timeout(self, *args, **kwargs):
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(httpx.AsyncClient, "request", timeout)
    with BackgroundServer(slow.app) as server:
        response = httpx.get(server.url + "/products")
    assert response.status_code == 504 and "did not respond within 0.5s" in response.json()["error"]


def test_proxy_is_thread_safe(proxy):
    def work():
        with httpx.Client(base_url=proxy.url) as http:
            for _ in range(5):
                http.get("/products/1")

    threads = [threading.Thread(target=work) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(proxy.exchanges) == 20
    assert len(proxy.build_contract().interactions) == 1


def test_proxy_rejects_bad_upstream():
    with pytest.raises(ValueError, match="upstream must be an http"):
        RecordingProxy("localhost:8000", "c", "p")


# ---------------------------------------------------------------------------
# HAR import
# ---------------------------------------------------------------------------


def har_entry(method, url, status, body=None, *, mime="application/json", request_body=None, headers=None, encoding=None):
    content: dict = {"mimeType": mime, "size": 0}
    if body is not None:
        text = body if isinstance(body, str) else json.dumps(body)
        if encoding == "base64":
            text = base64.b64encode(text.encode()).decode()
            content["encoding"] = "base64"
        content["text"] = text
    request: dict = {"method": method, "url": url, "headers": headers or [], "queryString": []}
    if request_body is not None:
        request["postData"] = {"mimeType": "application/json", "text": json.dumps(request_body)}
    return {"request": request, "response": {"status": status, "headers": [], "content": content}}


HAR = {
    "log": {
        "version": "1.2",
        "entries": [
            har_entry("GET", "https://api.example.com/v1/products/1?expand=true", 200, PRODUCTS[1]),
            har_entry("GET", "https://api.example.com/v1/products/2?expand=true", 200, PRODUCTS[2], encoding="base64"),
            har_entry("POST", "https://api.example.com/v1/products", 201, {"id": 4, "name": "Shelf"},
                      request_body={"name": "Shelf"}),
            har_entry("OPTIONS", "https://api.example.com/v1/products", 204,
                      headers=[{"name": "Access-Control-Request-Method", "value": "POST"}]),
            har_entry("GET", "https://api.example.com/v1/broken", 0),
            har_entry("GET", "https://cdn.example.com/app.js", 200, "console.log(1)", mime="text/javascript"),
            har_entry("GET", "https://api.example.com/v10/other", 200, {}),
            har_entry("GET", "https://api.example.com/v1", 200, {"service": "products"}),
            har_entry("GET", "https://api.example.com/v1/text", 200, "plain", mime="text/plain"),
            har_entry("GET", "https://api.example.com/v1/bad64", 200, "!!!", encoding=None) | {
                "response": {"status": 200, "headers": [], "content": {"mimeType": "application/json", "text": "@@@",
                                                                       "encoding": "base64"}}},
            "not an entry",
            {"request": {"url": "ws://api.example.com/v1/socket"}, "response": {"status": 101}},
            {"request": {"url": "https://api.example.com/v1/weird"}, "response": {"status": "abc"}},
        ],
    }
}


def test_record_from_har_with_base_url():
    contract = record_from_har(HAR, "web-shop", "product-service", base_url="https://api.example.com/v1/")
    assert contract.metadata == {"source": "har", "base_url": "https://api.example.com/v1/"}
    ids = [i.id for i in contract.interactions]
    assert ids == ["get-products-id-200", "post-products-201", "get-root-200", "get-text-200", "get-bad64-200"]
    product = contract.interaction("get-products-id-200")
    assert product.request.path == {"$regex": r"^/products/\d+$", "$example": "/products/1"}
    assert product.request.query == {"expand": "true"}
    assert product.response.body["discount"]["$nullable"] is True  # base64 sample decoded and merged
    assert product.response.headers == {"Content-Type": "application/json"}
    post = contract.interaction("post-products-201")
    assert post.request.body == {"name": {"$type": "string", "$example": "Shelf"}}
    text = contract.interaction("get-text-200")
    assert text.response.body == {"$type": "string", "$example": "plain"}
    assert contract.interaction("get-bad64-200").response.body is MISSING
    assert contract.lint() == []


def test_record_from_har_without_base_url_and_from_file_or_text(tmp_path):
    contract = record_from_har(HAR, "c", "p")
    paths = [i.request.example_path for i in contract.interactions]
    assert "/app.js" in paths and "/v1/products/1" in paths
    path = tmp_path / "traffic.har"
    path.write_text(json.dumps(HAR), encoding="utf-8")
    assert record_from_har(path, "c", "p").to_dict() == contract.to_dict()
    assert record_from_har(str(path), "c", "p").to_dict() == contract.to_dict()
    assert record_from_har(json.dumps(HAR), "c", "p").to_dict() == contract.to_dict()


@pytest.mark.parametrize(
    "har, message",
    [
        ({"nolog": {}}, "missing log.entries"),
        ({"log": {"entries": "x"}}, "missing log.entries"),
        ("{not json", "not valid JSON"),
        ("[1, 2]", "must be a JSON object"),
        ({"log": {"entries": []}}, "no usable HAR entries"),
    ],
)
def test_record_from_har_errors(har, message):
    with pytest.raises(ContractError, match=message):
        record_from_har(har, "c", "p")


def test_record_from_har_errors_for_files_and_filters(tmp_path):
    with pytest.raises(ContractError, match="cannot read HAR file"):
        record_from_har(tmp_path / "missing.har", "c", "p")
    array = tmp_path / "array.har"
    array.write_text("[1]")
    with pytest.raises(ContractError, match="must be a JSON object"):
        record_from_har(array, "c", "p")
    with pytest.raises(ContractError, match="under https://other.example"):
        record_from_har(HAR, "c", "p", base_url="https://other.example")
