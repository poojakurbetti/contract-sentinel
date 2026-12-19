"""product-service: the provider in the ContractSentinel demo.

``create_app("v1")`` is the release running in production. ``create_app("v2")`` is
the next release, and it has a breaking change:

* ``price`` is renamed to ``unit_price`` (in responses and in the create request);
* a new product is priced in ``JPY``, a currency the web-shop consumer does not accept.

Next to the public API the app has two test-only endpoints used by ContractSentinel's
provider verifier. They follow the language-neutral hook protocols, so a provider
written in Go, Java or Node.js would expose the same two endpoints:

* ``POST /_contract/state``: provider-state hook (``setup`` / ``teardown``);
* ``POST /_contract/messages``: message hook (returns the event a consumer expects).

Run it on its own::

    python examples/demo/product_service.py --variant v1 --port 8001
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import threading
from collections.abc import Callable
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

VARIANTS = ("v1", "v2")
CURRENCIES = {"v1": ("EUR", "USD", "GBP"), "v2": ("EUR", "USD", "GBP", "JPY")}

_SEED: list[dict[str, Any]] = [
    {
        "id": 10,
        "name": "Desk lamp",
        "price": 24.99,
        "currency": "EUR",
        "category": "lighting",
        "tags": ["home", "office"],
        "discount": None,
        "description": "Adjustable LED desk lamp",
        "created_at": "2026-01-15T09:30:00Z",
        "sku": "LIGH-0010",
    },
    {
        "id": 11,
        "name": "Floor lamp",
        "price": 89.0,
        "currency": "EUR",
        "category": "lighting",
        "tags": ["home"],
        "discount": 10.0,
        "created_at": "2026-02-02T14:00:00Z",
        "sku": "LIGH-0011",
    },
    {
        "id": 12,
        "name": "Oak desk",
        "price": 349.0,
        "currency": "USD",
        "category": "furniture",
        "tags": [],
        "discount": None,
        "description": "Solid oak standing desk",
        "created_at": "2026-02-20T08:15:00Z",
        "sku": "FURN-0012",
    },
]

# v2 starts selling in Japan.
_V2_EXTRA: list[dict[str, Any]] = [
    {
        "id": 13,
        "name": "Paper lantern",
        "price": 3200,
        "currency": "JPY",
        "category": "lighting",
        "tags": ["home"],
        "discount": None,
        "created_at": "2026-03-05T10:00:00Z",
        "sku": "LIGH-0013",
    },
]


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class ProductStore:
    """In-memory product catalogue (one per app instance, thread-safe)."""

    def __init__(self, variant: str) -> None:
        self.variant = variant
        self._lock = threading.Lock()
        self._products: dict[int, dict[str, Any]] = {}
        self.reset()

    def reset(self) -> None:
        seed = _SEED + (_V2_EXTRA if self.variant == "v2" else [])
        with self._lock:
            self._products = {p["id"]: copy.deepcopy(p) for p in seed}

    def list(self, category: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            items = [p for p in self._products.values() if category is None or p["category"] == category]
            return copy.deepcopy(sorted(items, key=lambda p: p["id"]))

    def get(self, product_id: int) -> dict[str, Any] | None:
        with self._lock:
            product = self._products.get(product_id)
            return copy.deepcopy(product) if product else None

    def create(self, name: str, price: float, currency: str, category: str) -> dict[str, Any]:
        with self._lock:
            product_id = max([99, *self._products]) + 1
            product = {
                "id": product_id,
                "name": name,
                "price": price,
                "currency": currency,
                "category": category,
                "tags": [],
                "discount": None,
                "created_at": _now(),
                "sku": f"{(category[:4] or 'GENR').upper()}-{product_id % 10000:04d}",
            }
            self._products[product_id] = product
            return copy.deepcopy(product)

    def ensure(self, product_id: int, **fields: Any) -> None:
        with self._lock:
            if product_id not in self._products:
                template = copy.deepcopy(_SEED[0])
                template.update(id=product_id, sku=f"LIGH-{product_id % 10000:04d}")
                self._products[product_id] = template
            self._products[product_id].update(fields)

    def delete(self, product_id: int) -> None:
        with self._lock:
            self._products.pop(product_id, None)


def render(product: dict[str, Any], variant: str) -> dict[str, Any]:
    """The JSON representation of a product for one API version."""
    if variant == "v1":
        return product
    return {("unit_price" if key == "price" else key): value for key, value in product.items()}


def price_changed_event(product: dict[str, Any], old_price: float, new_price: float) -> tuple[dict, dict]:
    """Build the ``product.price.changed`` event exactly as the service publishes it.

    The message hook calls this same function, so the contract checks real code.
    """
    payload = {
        "productId": product["id"],
        "oldPrice": old_price,
        "newPrice": new_price,
        "currency": product["currency"],
        "changedAt": _now(),
    }
    metadata = {"contentType": "application/json", "eventType": "product-price-changed"}
    return payload, metadata


# -- provider states ---------------------------------------------------------


def _state_products_exist(store: ProductStore, params: dict[str, Any]) -> None:
    category = str(params.get("category", "lighting"))
    if not store.list(category):
        store.create("Sample product", 10.0, "EUR", category)


def _state_product_exists(store: ProductStore, params: dict[str, Any]) -> None:
    store.ensure(int(params.get("id", 10)))


def _state_product_missing(store: ProductStore, params: dict[str, Any]) -> None:
    store.delete(int(params.get("id", 999)))


STATE_HANDLERS: dict[str, Callable[[ProductStore, dict[str, Any]], None]] = {
    "products exist": _state_products_exist,
    "product exists": _state_product_exists,
    "product does not exist": _state_product_missing,
}


# -- app ---------------------------------------------------------------------


def create_app(variant: str = "v1") -> Starlette:
    """Build the product-service ASGI app for API version ``v1`` or ``v2``."""
    if variant not in VARIANTS:
        raise ValueError(f"unknown variant {variant!r}; use one of {VARIANTS}")
    store = ProductStore(variant)
    price_field = "price" if variant == "v1" else "unit_price"

    async def list_products(request: Request) -> JSONResponse:
        items = [render(p, variant) for p in store.list(request.query_params.get("category"))]
        return JSONResponse({"items": items, "total": len(items)})

    async def get_product(request: Request) -> JSONResponse:
        product_id = request.path_params["product_id"]
        product = store.get(product_id)
        if product is None:
            return JSONResponse({"error": f"product {product_id} not found"}, status_code=404)
        return JSONResponse(render(product, variant))

    async def create_product(request: Request) -> JSONResponse:
        try:
            data = await request.json()
        except ValueError:
            return JSONResponse({"error": "request body must be JSON"}, status_code=422)
        problems = _validate_new_product(data, price_field, CURRENCIES[variant])
        if problems:
            return JSONResponse({"error": "invalid product", "details": problems}, status_code=422)
        product = store.create(data["name"], data[price_field], data["currency"], data["category"])
        return JSONResponse(
            render(product, variant), status_code=201, headers={"Location": f"/products/{product['id']}"}
        )

    async def state_hook(request: Request) -> JSONResponse:
        data = await request.json()
        if data.get("action", "setup") == "teardown":
            store.reset()
            return JSONResponse({"ok": True})
        name = data.get("state")
        handler = STATE_HANDLERS.get(name)
        if handler is None:
            known = sorted(STATE_HANDLERS)
            return JSONResponse({"error": f"unknown provider state {name!r}", "known": known}, status_code=400)
        handler(store, data.get("params") or {})
        return JSONResponse({"ok": True, "state": name})

    async def message_hook(request: Request) -> JSONResponse:
        data = await request.json()
        if data.get("channel") == "product.price.changed" or data.get("id") == "product-price-changed":
            product = store.get(10) or _SEED[0]
            payload, metadata = price_changed_event(product, old_price=product["price"], new_price=19.99)
            return JSONResponse({"payload": payload, "metadata": metadata})
        return JSONResponse({"error": f"no producer for message {data.get('id')!r}"}, status_code=404)

    routes = [
        Route("/products", list_products, methods=["GET"]),
        Route("/products", create_product, methods=["POST"]),
        Route("/products/{product_id:int}", get_product, methods=["GET"]),
        Route("/_contract/state", state_hook, methods=["POST"]),
        Route("/_contract/messages", message_hook, methods=["POST"]),
    ]
    app = Starlette(routes=routes)
    app.state.store = store
    app.state.variant = variant
    return app


def _validate_new_product(data: Any, price_field: str, currencies: tuple[str, ...]) -> list[str]:
    if not isinstance(data, dict):
        return ["body must be a JSON object"]
    problems = []
    if not isinstance(data.get("name"), str) or not data["name"]:
        problems.append("name: required, non-empty string")
    price = data.get(price_field)
    if isinstance(price, bool) or not isinstance(price, (int, float)) or price < 0:
        problems.append(f"{price_field}: required, number >= 0")
    if data.get("currency") not in currencies:
        problems.append(f"currency: must be one of {list(currencies)}")
    if not isinstance(data.get("category"), str):
        problems.append("category: required string")
    return problems


def main(argv: list[str] | None = None) -> None:
    """Serve product-service on 127.0.0.1 (for trying the CLI by hand)."""
    import uvicorn

    parser = argparse.ArgumentParser(description="Run the demo product-service.")
    parser.add_argument("--variant", choices=VARIANTS, default="v1")
    parser.add_argument("--port", type=int, default=8001)
    args = parser.parse_args(argv)
    uvicorn.run(create_app(args.variant), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
