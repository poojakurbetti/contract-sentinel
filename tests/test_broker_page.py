"""Tests for the broker's HTML page: content, escaping, the token rule, and what the store selects for it."""

from __future__ import annotations

import html
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from contractsentinel.broker import BrokerStore, create_broker_app
from contractsentinel.contract import Contract


def contract(consumer: str = "web", provider: str = "shop", field: str = "name") -> Contract:
    return Contract.from_dict({
        "consumer": consumer,
        "provider": provider,
        "interactions": [{
            "id": "get-product",
            "request": {"method": "GET", "path": "/products/10"},
            "response": {"status": 200, "body": {field: {"$type": "string", "$example": "x"}}},
        }],
    })


def record(store: BrokerStore, item: Contract, version: str, success: bool, results: dict[str, Any] | None = None) -> None:
    store.record_verification(provider=item.provider, provider_version=version, consumer=item.consumer,
                              content_hash=item.content_hash(), success=success, results=results)


def failure(message: str = "required field is missing", count: int = 1) -> dict[str, Any]:
    mismatches = [{"path": f"$.body.f{i}", "message": message} for i in range(count)]
    return {"results": [{"interaction_id": "ok", "passed": True},
                        {"interaction_id": "get-product", "passed": False, "error": None, "mismatches": mismatches}]}


@pytest.fixture()
def store() -> Any:
    with BrokerStore() as broker:
        yield broker


def page(store: BrokerStore) -> str:
    response = TestClient(create_broker_app(store)).get("/")
    assert response.status_code == 200
    return response.text


def text(markup: str) -> str:
    return " ".join(html.unescape(re.sub(r"<style>.*?</style>|<[^>]+>", " ", markup, flags=re.S)).split())


def test_page_shows_results_deployments_and_the_failure_reason(store: BrokerStore) -> None:
    item = contract()
    store.publish_contract(item, "1.0.0", "main")
    store.publish_contract(contract(consumer="mobile"), "5.0.0")
    record(store, item, "10", True)
    record(store, item, "11", False, failure(count=3))
    store.record_deployment("web", "1.0.0", "production")
    store.record_deployment("shop", "10", "production")
    shown = text(page(store))
    assert "web → shop" in shown and "mobile → shop" in shown
    assert "1.0.0 in production main 11 ✘ failed" in shown and "10 in production ✔ passed" in shown
    assert "get-product: $.body.f0: required field is missing (+2 more)" in shown
    assert "5.0.0 — not verified" in shown
    assert re.search(r"production shop 10 \d{4}-\d\d-\d\d \d\d:\d\d UTC production web 1\.0\.0", shown)
    assert "never passed yet" not in shown
    record(store, contract(consumer="mobile"), "11", False)
    assert "never passed yet" in text(page(store)) and "no details were recorded" in text(page(store))


def test_page_escapes_everything_and_loads_nothing(store: BrokerStore) -> None:
    evil = "<script>alert(1)</script>\"'><img src=http://evil.test/x onerror=alert(1)>"
    item = contract(consumer=f"c{evil}", provider=f"p{evil}")
    store.publish_contract(item, f"v{evil}", f"b{evil}")
    record(store, item, f"pv{evil}", False, {"results": [
        {"interaction_id": evil, "passed": False, "mismatches": [{"path": evil, "message": evil}]}]})
    store.record_deployment(f"c{evil}", f"v{evil}", f"e{evil}")
    store.record_deployment(f"p{evil}", f"pv{evil}", f"e{evil}")
    markup = page(store)
    assert "<script" not in markup and "<img" not in markup and "\"'>" not in markup
    for prefix in ("c", "p", "v", "b", "pv", "e"):
        assert html.escape(prefix + evil) in markup
    tags = set(re.findall(r"<([a-z0-9]+)", markup))
    assert not tags & {"a", "form", "iframe", "img", "link", "object", "script"}
    assert "src=" not in re.sub(r"<style>.*?</style>", "", html.unescape(markup).replace(evil, ""), flags=re.S)


def test_page_headers_token_rule_and_read_only(store: BrokerStore) -> None:
    client = TestClient(create_broker_app(store, token="s3cret"))
    refused = client.get("/")
    assert refused.status_code == 401 and "html" not in refused.headers["content-type"]
    assert client.get("/?token=s3cret").status_code == 401  # never accepted in the URL, where it would be logged
    allowed = client.get("/", headers={"Authorization": "Bearer s3cret"})
    assert allowed.status_code == 200 and "s3cret" not in allowed.text
    assert "default-src 'none'" in allowed.headers["content-security-policy"]
    assert allowed.headers["cache-control"] == "no-store"
    assert client.post("/", headers={"Authorization": "Bearer s3cret"}).status_code == 405


@pytest.mark.parametrize("results", [
    None, {}, {"results": None}, {"results": "x"}, {"results": [1]}, {"results": [{"passed": False}]},
    {"results": [{"interaction_id": "a", "passed": False, "mismatches": ["x"]}]}, {"results": [{"passed": True}]},
])
def test_page_survives_any_stored_results(store: BrokerStore, results: Any) -> None:
    store.publish_contract(contract(), "1")
    record(store, contract(), "2", False, results)
    assert "no details were recorded" in page(store)


def test_reasons_name_errors_and_are_shortened(store: BrokerStore) -> None:
    store.publish_contract(contract(), "1")
    record(store, contract(), "2", False, {"results": [{"interaction_id": "a", "passed": False, "error": "x" * 5000}]})
    (row,) = store.pairs()[0]["rows"]
    assert row["reason"].startswith("a: xxx") and row["reason"].endswith("…") and len(row["reason"]) == 300


def test_what_is_deployed_together_always_has_a_row(store: BrokerStore) -> None:
    """Even when that provider version never verified the contract, or newer results push it down."""
    old = contract()
    store.publish_contract(old, "1")
    record(store, old, "10", True)
    store.record_deployment("web", "1", "prod")
    store.record_deployment("shop", "9", "prod")
    rows = store.pairs()[0]["rows"]
    assert [(r["provider_version"], r["success"]) for r in rows] == [("9", None), ("10", True)]
    for i in range(20):
        store.publish_contract(contract(field=f"f{i}"), f"2.{i}")
    pair = store.pairs(max_rows=5)[0]
    assert len(pair["rows"]) == 6 and pair["rows"][-1]["provider_version"] == "9" and pair["hidden"] == 16


def test_versions_with_the_same_contract_share_a_row(store: BrokerStore) -> None:
    for i in range(10):
        store.publish_contract(contract(), f"1.{i}")
    store.record_deployment("web", "1.0", "prod")
    (row,) = store.pairs()[0]["rows"]
    assert [v["version"] for v in row["consumer_versions"]] == ["1.9", "1.8", "1.7", "1.0"] and row["more_versions"] == 6
    assert "and 6 more with the same contract" in page(store)


def test_page_of_a_database_made_by_0_1_0(tmp_path: Path) -> None:
    path = tmp_path / "broker.db"
    old = sqlite3.connect(path)
    old.executescript((Path(__file__).parent / "fixtures" / "broker-0.1.0.sql").read_text(encoding="utf-8"))
    old.close()
    with BrokerStore(path) as store:
        shown = text(page(store))
    assert "get-product: $.body.name: required field is missing" in shown and "10 in prod ✔ passed" in shown
