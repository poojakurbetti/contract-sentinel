"""web-shop's consumer contract tests.

``ProductClient`` runs against a ContractSentinel mock of product-service that is
built from the contract file, so the client code and the contract cannot drift apart:

* a request the contract does not describe gets HTTP 500 and the test fails;
* an interaction that no test exercises fails ``assert_all_used()`` at the end.

Run them with ``python -m pytest examples/demo/web_shop``.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from contractsentinel.contract import Contract
from contractsentinel.matchers import example_of
from contractsentinel.mock_server import MockServer
from examples.demo.web_shop.client import ProductClient, ProductNotFound, parse_price_changed

CONTRACT = Path(__file__).resolve().parents[1] / "contracts" / "web-shop--product-service.yaml"


@pytest.fixture(scope="module")
def contract() -> Contract:
    return Contract.load(CONTRACT)


@pytest.fixture(scope="module")
def mock(contract: Contract) -> Iterator[MockServer]:
    with MockServer(contract) as server:
        yield server


@pytest.fixture()
def client(mock: MockServer) -> Iterator[ProductClient]:
    with ProductClient(mock.url) as product_client:
        yield product_client
    mock.set_states([])


def test_lists_products_in_a_category(client: ProductClient) -> None:
    products = client.list_products(category="lighting")

    assert products, "the contract promises at least one product"
    assert products[0].name == "Desk lamp"
    assert products[0].currency in {"EUR", "USD", "GBP"}


def test_gets_one_product(client: ProductClient) -> None:
    product = client.get_product(10)

    assert product.id == 10
    assert product.price >= 0
    # discount is $optional in the contract, so the client must cope without it
    assert product.discount is None
    assert product.final_price == product.price
    assert product.created_at is not None and product.created_at.year == 2026


def test_missing_product_raises_not_found(mock: MockServer, client: ProductClient) -> None:
    # The provider state picks the 404 interaction for this request.
    mock.set_states(["product does not exist"])

    with pytest.raises(ProductNotFound):
        client.get_product(999)


def test_creates_a_product(client: ProductClient) -> None:
    product = client.create_product("Reading lamp", 39.5, currency="EUR", category="lighting")

    assert product.id == 42
    assert product.name == "Reading lamp"


def test_reads_the_price_changed_event(contract: Contract) -> None:
    payload = example_of(contract.message("product-price-changed").payload)

    change = parse_price_changed(payload)

    assert change.product_id == 10
    assert change.is_price_drop


def test_every_interaction_in_the_contract_was_used(mock: MockServer) -> None:
    # Keep this test last: it fails if the contract promises more than the client uses.
    mock.assert_all_used()
