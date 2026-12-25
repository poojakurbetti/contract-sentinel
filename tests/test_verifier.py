"""Tests for provider verification (contractsentinel.verifier) against real HTTP providers."""

from __future__ import annotations

import asyncio
import json
import xml.etree.ElementTree as ET

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from contractsentinel._server import BackgroundServer, free_port
from contractsentinel.contract import Contract
from contractsentinel.mock_server import MockServer
from contractsentinel.verifier import InteractionResult, ProviderVerifier, VerificationReport

# ---------------------------------------------------------------------------
# A small provider with a state hook and a message hook
# ---------------------------------------------------------------------------


class Provider:
    def __init__(self) -> None:
        self.products: dict[int, dict] = {}
        self.hook_calls: list[dict] = []
        self.variant = "v1"
        self.app = Starlette(
            routes=[
                Route("/products", self.list_products, methods=["GET"]),
                Route("/products", self.create_product, methods=["POST"]),
                Route("/products/{pid:int}", self.get_product, methods=["GET"]),
                Route("/html", lambda r: Response("<html>oops</html>", media_type="text/html")),
                Route("/slow", self.slow),
                Route("/secure", self.secure),
                Route("/form", self.form, methods=["POST"]),
                Route("/text", self.text, methods=["POST"]),
                Route("/echo-query", lambda r: JSONResponse({k: r.query_params.getlist(k) for k in r.query_params})),
                Route("/_state", self.state, methods=["POST"]),
                Route("/_messages", self.messages, methods=["POST"]),
            ]
        )

    def product(self, pid: int) -> dict:
        item = {"id": pid, "name": f"Product {pid}", "currency": "EUR"}
        item["price" if self.variant == "v1" else "unit_price"] = 9.5
        return item

    async def list_products(self, request: Request) -> Response:
        return JSONResponse([self.product(p) for p in sorted(self.products)])

    async def create_product(self, request: Request) -> Response:
        data = await request.json()
        return JSONResponse({**self.product(42), "name": data["name"]}, status_code=201)

    async def get_product(self, request: Request) -> Response:
        pid = request.path_params["pid"]
        if pid not in self.products:
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse(self.product(pid))

    async def slow(self, request: Request) -> Response:
        await asyncio.sleep(1.0)
        return JSONResponse({})

    async def secure(self, request: Request) -> Response:
        if request.headers.get("authorization") != "Bearer real-token":
            return JSONResponse({"error": "unauthorised"}, status_code=401)
        return JSONResponse({"ok": True})

    async def form(self, request: Request) -> Response:
        form = await request.form()
        return JSONResponse({"name": form["name"], "active": form["active"]})

    async def text(self, request: Request) -> Response:
        return PlainTextResponse((await request.body()).decode().upper())

    async def state(self, request: Request) -> Response:
        data = await request.json()
        self.hook_calls.append(data)
        if data["state"] == "explode" and data["action"] == "setup":
            return PlainTextResponse("database is down", status_code=500)
        if data["state"] == "sticky" and data["action"] == "teardown":
            return PlainTextResponse("cannot clean up", status_code=500)
        if data["state"] == "product exists":
            pid = int(data["params"].get("id", 10))
            if data["action"] == "setup":
                self.products[pid] = {}
            else:
                self.products.pop(pid, None)
        return JSONResponse({"ok": True})

    async def messages(self, request: Request) -> Response:
        data = await request.json()
        self.hook_calls.append({"message": data})
        mid = data["id"]
        if mid == "price-changed":
            return JSONResponse({"payload": {"productId": 10, "price": 12.5}, "metadata": {"topic": "prices"}})
        if mid == "text-message":
            return PlainTextResponse("not json")
        if mid == "no-payload":
            return JSONResponse({"body": {}})
        return JSONResponse({"error": "unknown message"}, status_code=404)


@pytest.fixture(scope="module")
def provider():
    p = Provider()
    with BackgroundServer(p.app) as server:
        p.url = server.url
        yield p


@pytest.fixture(autouse=True)
def reset_provider(request):
    if "provider" in request.fixturenames:
        p = request.getfixturevalue("provider")
        p.products.clear()
        p.hook_calls.clear()
        p.variant = "v1"


PRODUCT = {
    "id": {"$type": "integer", "$example": 10},
    "name": {"$type": "string", "$example": "Desk lamp"},
    "price": {"$type": "number", "$min": 0, "$example": 9.5},
    "currency": {"$enum": ["EUR", "USD"]},
}


def contract(*interactions, messages=()) -> Contract:
    return Contract.from_dict(
        {"consumer": "web-shop", "provider": "product-service", "interactions": list(interactions), "messages": list(messages)}
    )


GET_PRODUCT = {
    "id": "get-product",
    "description": "fetch one product",
    "given": [{"state": "product exists", "params": {"id": 10}}],
    "request": {"method": "GET", "path": "/products/10", "headers": {"Accept": "application/json"}},
    "response": {"status": 200, "headers": {"Content-Type": "application/json"}, "body": PRODUCT},
}
MISSING_PRODUCT = {
    "id": "get-missing-product",
    "request": {"path": "/products/999"},
    "response": {"status": 404, "body": {"error": {"$type": "string"}}},
}
PRICE_CHANGED = {
    "id": "price-changed",
    "description": "price change event",
    "channel": "product.price.changed",
    "given": ["product exists"],
    "payload": {"productId": {"$type": "integer"}, "price": {"$type": "number"}},
    "metadata": {"topic": "prices"},
}


# ---------------------------------------------------------------------------
# Happy path and reports
# ---------------------------------------------------------------------------


def test_passes_with_state_and_message_hooks(provider):
    c = contract(GET_PRODUCT, MISSING_PRODUCT, messages=[PRICE_CHANGED])
    verifier = ProviderVerifier(
        provider.url, state_url=provider.url + "/_state", message_url=provider.url + "/_messages", provider_version="1.0.0"
    )
    assert verifier.preflight(c) == []
    report = verifier.verify(c)
    assert report.passed, report.to_text()
    assert report.summary() == {"total": 3, "passed": 3, "failed": 0}
    assert report.provider_version == "1.0.0" and report.content_hash == c.content_hash()
    assert report.started_at <= report.finished_at

    setup, teardown, message = provider.hook_calls
    assert setup == {"action": "setup", "state": "product exists", "params": {"id": 10},
                     "consumer": "web-shop", "provider": "product-service"}
    assert teardown["action"] == "teardown" and teardown["state"] == "product exists"
    assert message["message"] == {"id": "price-changed", "description": "price change event",
                                  "channel": "product.price.changed", "states": [{"state": "product exists", "params": {}}]}

    first = report.results[0]
    assert first.kind == "http" and first.request["method"] == "GET"
    assert first.request["url"] == provider.url + "/products/10"
    assert first.response["status"] == 200 and first.response["body"]["id"] == 10
    assert report.results[2].kind == "message" and report.results[2].response["metadata"] == {"topic": "prices"}


def test_report_formats_and_roundtrip(provider):
    provider.variant = "v2"  # price renamed to unit_price
    c = contract(GET_PRODUCT, MISSING_PRODUCT)
    report = ProviderVerifier(provider.url, state_url=provider.url + "/_state", provider_version="2.0.0").verify(c)
    assert not report.passed
    assert report.summary() == {"total": 2, "passed": 1, "failed": 1}
    failure = report.failures[0]
    assert failure.status == "FAIL"
    assert [(m.path, m.rule) for m in failure.mismatches] == [("$.body.price", "required")]

    text = report.to_text()
    assert "Verifying web-shop -> product-service (provider version 2.0.0)" in text
    assert "FAIL  get-product  fetch one product" in text
    assert "$.body.price: required field is missing" in text
    assert "expected: number >= 0" in text and "actual:   <missing>" in text and "rule:     required" in text
    assert text.endswith("Result: FAIL")

    markdown = report.to_markdown()
    assert "❌" in markdown and "`$.body.price`" in markdown and "| FAIL | `get-product`" in markdown

    junit = ET.fromstring(report.to_junit_xml())
    assert junit.get("tests") == "2" and junit.get("failures") == "1"
    failed_case = junit.find("testcase/failure")
    assert failed_case is not None and "$.body.price" in failed_case.get("message")

    data = json.loads(json.dumps(report.to_dict()))
    assert data["passed"] is False and data["summary"]["failed"] == 1
    again = VerificationReport.from_dict(data)
    assert again.to_dict() == report.to_dict()
    assert again.results[0].mismatches[0].path == "$.body.price"


def test_passing_report_formats(provider):
    provider.products[10] = {}
    report = ProviderVerifier(provider.url, state_handlers={"product exists": lambda p: None}).verify(contract(GET_PRODUCT))
    assert "✅" in report.to_markdown() and "provider version" not in report.to_text()
    assert ET.fromstring(report.to_junit_xml()).get("failures") == "0"


def test_interaction_result_status_and_from_dict_defaults():
    error = InteractionResult("a", "", "http", passed=False, error="boom")
    assert error.status == "ERROR" and error.problem_lines() == ["error: boom"]
    assert InteractionResult.from_dict({"interaction_id": "x"}).kind == "http"


# ---------------------------------------------------------------------------
# Provider states
# ---------------------------------------------------------------------------


def test_states_teardown_in_reverse_order(provider):
    interaction = {**MISSING_PRODUCT, "given": ["first", {"state": "second", "params": {"n": 2}}]}
    report = ProviderVerifier(provider.url, state_url=provider.url + "/_state").verify(contract(interaction))
    assert report.passed
    assert [(c["action"], c["state"]) for c in provider.hook_calls] == [
        ("setup", "first"), ("setup", "second"), ("teardown", "second"), ("teardown", "first"),
    ]


def test_failed_state_setup_is_an_error_naming_the_state(provider):
    interaction = {**MISSING_PRODUCT, "given": ["first", "explode", "never"]}
    result = ProviderVerifier(provider.url, state_url=provider.url + "/_state").verify(contract(interaction)).results[0]
    assert not result.passed and result.status == "ERROR"
    assert "provider state setup failed for 'explode'" in result.error
    assert "HTTP 500: database is down" in result.error
    assert result.request == {}  # the interaction itself was never sent
    # only the state that was set up is torn down
    assert [(c["action"], c["state"]) for c in provider.hook_calls] == [
        ("setup", "first"), ("setup", "explode"), ("teardown", "first"),
    ]


def test_failing_teardown_is_a_warning_not_a_failure(provider):
    interaction = {**MISSING_PRODUCT, "given": ["sticky"]}
    result = ProviderVerifier(provider.url, state_url=provider.url + "/_state").verify(contract(interaction)).results[0]
    assert result.passed
    assert result.warnings and "teardown failed for 'sticky'" in result.warnings[0]
    assert "warning: provider state teardown failed" in "\n".join(result.problem_lines())


def test_python_state_handlers_and_teardown_callable(provider):
    seen: list = []

    def setup(params):
        seen.append(("setup", params))
        provider.products[params["id"]] = {}

    def teardown():
        seen.append(("teardown",))
        provider.products.clear()

    verifier = ProviderVerifier(provider.url, state_handlers={"product exists": setup}, teardown=teardown)
    report = verifier.verify(contract(GET_PRODUCT, MISSING_PRODUCT))
    assert report.passed, report.to_text()
    assert seen == [("setup", {"id": 10}), ("teardown",), ("teardown",)]


def test_python_handler_wins_over_state_url(provider):
    verifier = ProviderVerifier(
        provider.url, state_url=provider.url + "/_state", state_handlers={"product exists": lambda p: provider.products.update({10: {}})}
    )
    assert verifier.verify(contract(GET_PRODUCT)).passed
    assert provider.hook_calls == []


def test_handler_errors_and_teardown_exceptions(provider):
    def broken(params):
        raise KeyError("id")

    def bad_teardown():
        raise RuntimeError("cleanup crashed")

    result = ProviderVerifier(provider.url, state_handlers={"product exists": broken}, teardown=bad_teardown).verify(
        contract(GET_PRODUCT)
    ).results[0]
    assert "handler raised KeyError" in result.error and "'product exists'" in result.error
    assert result.warnings == ["teardown() raised RuntimeError: cleanup crashed"]


def test_missing_state_handler_fails_the_interaction(provider):
    result = ProviderVerifier(provider.url).verify(contract(GET_PRODUCT)).results[0]
    assert result.error == "no handler for provider state 'product exists' (add state_handlers or state_url)"


def test_unreachable_state_hook(provider):
    dead = f"http://127.0.0.1:{free_port()}/_state"
    result = ProviderVerifier(provider.url, state_url=dead).verify(contract(GET_PRODUCT)).results[0]
    assert "state hook not reachable at" in result.error and "'product exists'" in result.error


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------


def test_preflight_lists_every_problem_at_once():
    c = contract(
        GET_PRODUCT,
        {**MISSING_PRODUCT, "given": ["no products", "product exists"]},
        messages=[PRICE_CHANGED, {"id": "other", "payload": {}}],
    )
    problems = ProviderVerifier("http://127.0.0.1:9").preflight(c)
    assert problems[0] == (
        "the contract uses 2 provider state(s) but neither state_url nor state_handlers is configured"
    )
    assert any("'product exists' (used by get-product, get-missing-product, price-changed)" in p for p in problems)
    assert any("'no products'" in p for p in problems)
    assert any("no source for message 'price-changed'" in p for p in problems)
    assert any("no source for message 'other'" in p for p in problems)

    partial = ProviderVerifier("http://127.0.0.1:9", state_handlers={"product exists": print})
    assert [p for p in partial.preflight(c) if "state" in p] == [
        "no handler for provider state 'no products' (used by get-missing-product): "
        "add state_handlers['no products'] or set state_url"
    ]


def test_preflight_checks_hooks_are_reachable(provider):
    c = contract(GET_PRODUCT, messages=[{**PRICE_CHANGED, "given": []}])
    ok = ProviderVerifier(provider.url, state_url=provider.url + "/_state", message_url=provider.url + "/_messages")
    assert ok.preflight(c) == []
    dead = f"http://127.0.0.1:{free_port()}"
    broken = ProviderVerifier(provider.url, state_url=dead + "/_state", message_url=dead + "/_messages")
    problems = broken.preflight(c)
    assert len(problems) == 2
    assert problems[0].startswith(f"state hook not reachable at {dead}/_state")
    assert problems[1].startswith(f"message hook not reachable at {dead}/_messages")
    assert broken.preflight(c, check_hooks=False) == []


def test_message_hook_receives_states_so_preflight_needs_no_handler(provider):
    c = contract(messages=[PRICE_CHANGED])
    assert ProviderVerifier(provider.url, message_url=provider.url + "/_messages").preflight(c, check_hooks=False) == []


# ---------------------------------------------------------------------------
# Failures are clear and never crash
# ---------------------------------------------------------------------------


def test_status_mismatch_and_non_json_body(provider):
    c = contract(
        {**GET_PRODUCT, "given": []},  # product does not exist -> 404
        {"id": "html", "request": {"path": "/html"}, "response": {"status": 200, "body": {"ok": True}}},
    )
    not_found, html = ProviderVerifier(provider.url).verify(c).results
    assert not_found.mismatches[0].path == "$.status" and not_found.mismatches[0].actual == 404
    assert '    provider body: {"error": "not found"}' in not_found.problem_lines()
    assert [(m.path, m.rule) for m in html.mismatches] == [("$.body", "json")]
    assert html.response["body"] == "<html>oops</html>"


def test_unreachable_provider_is_an_error_not_a_crash():
    url = f"http://127.0.0.1:{free_port()}"
    report = ProviderVerifier(url).verify(contract(MISSING_PRODUCT))
    result = report.results[0]
    assert result.status == "ERROR" and result.error.startswith(f"provider not reachable at {url}")
    assert "ERROR get-missing-product" in report.to_text()


def test_retries_only_connection_errors_and_notes_it(provider, monkeypatch):
    original = httpx.Client.request
    calls = {"n": 0}

    def flaky(self, method, url, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("connection refused")
        return original(self, method, url, **kwargs)

    monkeypatch.setattr(httpx.Client, "request", flaky)
    result = ProviderVerifier(provider.url, retries=2, retry_delay=0).verify(contract(MISSING_PRODUCT)).results[0]
    assert result.passed and calls["n"] == 2
    assert result.warnings == [f"connection to {provider.url}/products/999 failed at first; it succeeded after 1 retry"]


def test_retries_give_up_with_attempt_count():
    url = f"http://127.0.0.1:{free_port()}"
    result = ProviderVerifier(url, retries=2, retry_delay=0).verify(contract(MISSING_PRODUCT)).results[0]
    assert "gave up after 3 attempts" in result.error


def test_assertion_failures_are_not_retried(provider, monkeypatch):
    original = httpx.Client.request
    calls = {"n": 0}

    def counting(self, method, url, **kwargs):
        calls["n"] += 1
        return original(self, method, url, **kwargs)

    monkeypatch.setattr(httpx.Client, "request", counting)
    result = ProviderVerifier(provider.url, retries=3).verify(contract({**GET_PRODUCT, "given": []})).results[0]
    assert not result.passed and calls["n"] == 1


def test_timeout_is_an_error(provider):
    c = contract({"id": "slow", "request": {"path": "/slow"}, "response": {"status": 200}})
    result = ProviderVerifier(provider.url, timeout=0.2).verify(c).results[0]
    assert result.error == f"provider did not respond within 0.2s (GET {provider.url}/slow)"


def test_other_transport_errors_and_connect_timeouts(provider, monkeypatch):
    def raiser(exc):
        def request(self, method, url, **kwargs):
            raise exc

        return request

    c = contract(MISSING_PRODUCT)
    monkeypatch.setattr(httpx.Client, "request", raiser(httpx.RemoteProtocolError("bad frame")))
    assert "failed: RemoteProtocolError: bad frame" in ProviderVerifier(provider.url).verify(c).results[0].error
    monkeypatch.setattr(httpx.Client, "request", raiser(httpx.ConnectTimeout("slow connect")))
    assert "connection timed out" in ProviderVerifier(provider.url).verify(c).results[0].error


def test_unexpected_internal_errors_are_contained(provider, monkeypatch):
    verifier = ProviderVerifier(provider.url)
    monkeypatch.setattr(verifier, "_build_request", lambda interaction: 1 / 0)
    report = verifier.verify(contract(MISSING_PRODUCT, {**MISSING_PRODUCT, "id": "second"}))
    assert [r.error for r in report.results] == [
        "unexpected error while verifying 'get-missing-product': ZeroDivisionError: division by zero",
        "unexpected error while verifying 'second': ZeroDivisionError: division by zero",
    ]


# ---------------------------------------------------------------------------
# Request building
# ---------------------------------------------------------------------------


def test_extra_headers_override_contract_and_are_redacted(provider):
    c = contract(
        {"id": "secure", "request": {"path": "/secure", "headers": {"authorization": "Bearer example"}},
         "response": {"status": 200, "body": {"ok": True}}}
    )
    result = ProviderVerifier(provider.url, extra_headers={"Authorization": "Bearer real-token"}).verify(c).results[0]
    assert result.passed, result.problem_lines()
    assert result.request["headers"] == {"Authorization": "***"}


def test_query_building(provider):
    c = contract(
        {
            "id": "q",
            "request": {
                "path": "/echo-query",
                "query": {
                    "flag": True,
                    "tag": ["a", "b"],
                    "page": {"$type": "integer", "$example": 2},
                    "skip": {"$regex": "\\d+", "$optional": True},
                    "opt": {"$type": "string", "$optional": True, "$example": "yes"},
                },
            },
            "response": {"status": 200, "body": {"flag": ["true"], "tag": ["a", "b"], "page": ["2"], "opt": ["yes"]}},
        }
    )
    result = ProviderVerifier(provider.url).verify(c).results[0]
    assert result.passed, result.problem_lines()
    assert result.request["query"] == {"flag": "true", "tag": ["a", "b"], "page": "2", "opt": "yes"}


def test_json_form_and_text_bodies(provider):
    c = contract(
        {"id": "json", "request": {"method": "POST", "path": "/products",
                                   "body": {"name": {"$type": "string", "$example": "Lamp"}}},
         "response": {"status": 201, "body": {"name": "Lamp", "id": {"$type": "integer"}}}},
        {"id": "form", "request": {"method": "POST", "path": "/form",
                                   "headers": {"Content-Type": "application/x-www-form-urlencoded"},
                                   "body": {"name": "Lamp", "active": True}},
         "response": {"status": 200, "body": {"name": "Lamp", "active": "true"}}},
        {"id": "text", "request": {"method": "POST", "path": "/text", "headers": {"Content-Type": "text/plain"},
                                   "body": "hello"},
         "response": {"status": 200, "headers": {"Content-Type": "text/plain"}, "body": "HELLO"}},
        {"id": "json-declared", "request": {"method": "POST", "path": "/products",
                                            "headers": {"Content-Type": "application/json"}, "body": {"name": "X"}},
         "response": {"status": 201}},
        {"id": "optional-header", "request": {"path": "/products/999",
                                              "headers": {"X-Trace": {"$type": "string", "$optional": True}}},
         "response": {"status": 404}},
    )
    results = ProviderVerifier(provider.url).verify(c).results
    assert [r.passed for r in results] == [True] * 5, [r.problem_lines() for r in results]
    assert results[0].request["headers"]["Content-Type"] == "application/json"
    assert results[2].request["body"] == "hello"
    assert "X-Trace" not in results[4].request["headers"]


def test_strict_mode_global_and_per_interaction(provider):
    provider.products[10] = {}
    loose = {**GET_PRODUCT, "given": [], "response": {"status": 200, "body": {"id": {"$type": "integer"}}}}
    assert ProviderVerifier(provider.url).verify(contract(loose)).passed
    strict_report = ProviderVerifier(provider.url, strict=True).verify(contract(loose))
    assert {m.path for m in strict_report.results[0].mismatches} == {"$.body.name", "$.body.price", "$.body.currency"}
    assert ProviderVerifier(provider.url, strict=True).verify(contract({**loose, "strict": False})).passed
    assert not ProviderVerifier(provider.url).verify(contract({**loose, "strict": True})).passed


def test_path_without_leading_slash_and_base_url_prefix(provider):
    c = contract({"id": "x", "request": {"path": "products/999"}, "response": {"status": 404}})
    assert ProviderVerifier(provider.url + "/").verify(c).passed


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


def test_message_handlers_payload_tuple_and_errors(provider):
    c = contract(
        messages=[
            {"id": "plain", "payload": {"n": {"$type": "integer"}}},
            {"id": "with-meta", "payload": {"n": 1}, "metadata": {"topic": {"$regex": "prices.*", "$example": "prices"}}},
            {"id": "wrong", "payload": {"n": {"$type": "integer"}}, "metadata": {"topic": "prices"}},
            {"id": "raises", "payload": {}},
            {"id": "stateful", "given": ["ready"], "payload": {}},
        ]
    )
    calls = []
    verifier = ProviderVerifier(
        provider.url,
        message_handlers={
            "plain": lambda: {"n": 1},
            "with-meta": lambda: ({"n": 1}, {"topic": "prices.eu"}),
            "wrong": lambda: ({"n": "one"}, None),
            "raises": lambda: [][0],
            "stateful": lambda: {},
        },
        state_handlers={"ready": lambda params: calls.append("ready")},
    )
    plain, meta, wrong, raises, stateful = verifier.verify(c).results
    assert plain.passed and meta.passed and stateful.passed and calls == ["ready"]
    assert [m.path for m in wrong.mismatches] == ["$.payload.n", "$.metadata.topic"]
    assert "message handler for 'raises' raised IndexError" in raises.error
    assert plain.request == {"source": "handler", "message_id": "plain"}


def test_message_strict_mode(provider):
    c = contract(messages=[{"id": "m", "payload": {"a": 1}}])
    handlers = {"m": lambda: {"a": 1, "b": 2}}
    assert ProviderVerifier(provider.url, message_handlers=handlers).verify(c).passed
    result = ProviderVerifier(provider.url, message_handlers=handlers, strict=True).verify(c).results[0]
    assert result.mismatches[0].path == "$.payload.b"


def test_message_hook_errors(provider):
    c = contract(
        messages=[
            {"id": "text-message", "payload": {}},
            {"id": "no-payload", "payload": {}},
            {"id": "unknown", "payload": {}},
            {"id": "price-changed", "payload": {"productId": {"$type": "string"}}},
        ]
    )
    text, no_payload, unknown, wrong = ProviderVerifier(provider.url, message_url=provider.url + "/_messages").verify(c).results
    assert "did not return JSON" in text.error and "not json" in text.error
    assert "must be a JSON object with a 'payload' key" in no_payload.error
    assert "returned HTTP 404 for message 'unknown'" in unknown.error
    assert wrong.mismatches[0].path == "$.payload.productId" and wrong.request["source"] == "hook"


def test_message_hook_unreachable_and_timeout(provider, monkeypatch):
    c = contract(messages=[{"id": "m", "payload": {}}])
    dead = f"http://127.0.0.1:{free_port()}/_messages"
    assert "message hook not reachable at" in ProviderVerifier(provider.url, message_url=dead).verify(c).results[0].error

    def timeout(self, method, url, **kwargs):
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(httpx.Client, "request", timeout)
    result = ProviderVerifier(provider.url, message_url=provider.url + "/_messages").verify(c).results[0]
    assert "did not respond within" in result.error


def test_message_without_source():
    result = ProviderVerifier("http://127.0.0.1:9").verify(contract(messages=[{"id": "m", "payload": {}}])).results[0]
    assert result.error == "no source for message 'm': add message_handlers['m'] or set message_url"


def test_state_hook_timeout(provider, monkeypatch):
    def timeout(self, method, url, **kwargs):
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(httpx.Client, "request", timeout)
    result = ProviderVerifier(provider.url, state_url=provider.url + "/_state").verify(contract(GET_PRODUCT)).results[0]
    assert "state hook" in result.error and "did not respond within" in result.error


def test_preflight_hook_timeout(provider, monkeypatch):
    def timeout(self, method, url, **kwargs):
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(httpx.Client, "request", timeout)
    problems = ProviderVerifier(provider.url, state_url=provider.url + "/_state").preflight(contract(GET_PRODUCT))
    assert problems and "did not answer within" in problems[0]


# ---------------------------------------------------------------------------
# Configuration is validated up front
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"base_url": "localhost:8000"}, "base_url must be an absolute http:// or https:// URL"),
        ({"base_url": "ftp://example.com"}, "base_url"),
        ({"base_url": "http://ok", "state_url": "/_state"}, "state_url"),
        ({"base_url": "http://ok", "message_url": "nope"}, "message_url"),
        ({"base_url": "http://ok", "timeout": 0}, "timeout must be a positive"),
        ({"base_url": "http://ok", "retries": -1}, "retries must be 0 or more"),
    ],
)
def test_invalid_configuration_is_rejected(kwargs, message):
    base_url = kwargs.pop("base_url")
    with pytest.raises(ValueError, match=message):
        ProviderVerifier(base_url, **kwargs)


# ---------------------------------------------------------------------------
# A contract always verifies against its own mock
# ---------------------------------------------------------------------------


def test_contract_verifies_against_its_own_mock():
    c = contract(
        {**GET_PRODUCT, "given": []},
        {"id": "create", "request": {"method": "POST", "path": "/products",
                                     "body": {"name": {"$type": "string", "$example": "Lamp"}}},
         "response": {"status": 201, "body": PRODUCT}},
    )
    with MockServer(c) as mock:
        report = ProviderVerifier(mock.url).verify(c)
        assert report.passed, report.to_text()
        mock.assert_all_used()


def test_pending_changes_ok_but_never_passed():
    failed = InteractionResult("a", "a", "http", passed=False, error="boom")
    report = VerificationReport("web", "shop", "1", "h" * 64, [failed], "", "", pending=True)
    assert report.ok and not report.passed and report.outcome == "PENDING"
    assert VerificationReport.from_dict(report.to_dict()) == report
    report.pending = False
    assert not report.ok and report.outcome == "FAIL" and report.pending_note == ""
