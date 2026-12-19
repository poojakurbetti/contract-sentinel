"""web-shop's client for product-service: the code the consumer contract protects."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any

import httpx


class ProductNotFound(LookupError):
    """product-service has no product with this id."""

    def __init__(self, product_id: int) -> None:
        super().__init__(f"product {product_id} not found")
        self.product_id = product_id


def _parse_time(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


@dataclass(frozen=True)
class Product:
    """A product as the web-shop uses it."""

    id: int
    name: str
    price: float
    currency: str
    category: str | None = None
    tags: tuple[str, ...] = ()
    discount: float | None = None
    description: str | None = None
    created_at: dt.datetime | None = None

    @property
    def final_price(self) -> float:
        """Price after the discount, if there is one."""
        return round(self.price - (self.discount or 0.0), 2)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Product:
        return cls(
            id=int(data["id"]),
            name=str(data["name"]),
            price=float(data["price"]),
            currency=str(data["currency"]),
            category=data.get("category"),
            tags=tuple(data.get("tags") or ()),
            discount=data.get("discount"),
            description=data.get("description"),
            created_at=_parse_time(data.get("created_at")),
        )


@dataclass(frozen=True)
class PriceChange:
    """The ``product.price.changed`` event, as the web-shop's price-alert worker reads it."""

    product_id: int
    old_price: float
    new_price: float
    currency: str
    changed_at: dt.datetime | None = field(default=None)

    @property
    def is_price_drop(self) -> bool:
        return self.new_price < self.old_price


def parse_price_changed(payload: dict[str, Any]) -> PriceChange:
    """Turn a ``product.price.changed`` message payload into a ``PriceChange``."""
    return PriceChange(
        product_id=int(payload["productId"]),
        old_price=float(payload["oldPrice"]),
        new_price=float(payload["newPrice"]),
        currency=str(payload["currency"]),
        changed_at=_parse_time(payload.get("changedAt")),
    )


class ProductClient:
    """Small HTTP client for product-service, built on httpx."""

    def __init__(self, base_url: str, *, timeout: float = 5.0) -> None:
        self._http = httpx.Client(base_url=base_url, timeout=timeout, headers={"Accept": "application/json"})

    def get_product(self, product_id: int) -> Product:
        response = self._http.get(f"/products/{product_id}")
        if response.status_code == 404:
            raise ProductNotFound(product_id)
        response.raise_for_status()
        return Product.from_json(response.json())

    def list_products(self, category: str | None = None) -> list[Product]:
        params = {"category": category} if category else None
        response = self._http.get("/products", params=params)
        response.raise_for_status()
        return [Product.from_json(item) for item in response.json()["items"]]

    def create_product(self, name: str, price: float, currency: str = "EUR", category: str = "general") -> Product:
        body = {"name": name, "price": price, "currency": currency, "category": category}
        response = self._http.post("/products", json=body)
        response.raise_for_status()
        return Product.from_json(response.json())

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> ProductClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
