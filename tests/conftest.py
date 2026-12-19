"""Shared fixtures for the CLI, MCP and demo tests: the demo files and running demo providers."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from examples.demo.product_service import create_app

from contractsentinel._server import BackgroundServer

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_DIR = REPO_ROOT / "examples" / "demo"
CONTRACT = DEMO_DIR / "contracts" / "web-shop--product-service.yaml"
SPEC_V1 = DEMO_DIR / "openapi" / "product-service.v1.yaml"
SPEC_V2 = DEMO_DIR / "openapi" / "product-service.v2.yaml"

HAR = {
    "log": {
        "version": "1.2",
        "creator": {"name": "tests", "version": "1"},
        "entries": [
            {
                "request": {
                    "method": "GET",
                    "url": f"http://127.0.0.1:8001/products/{product_id}",
                    "headers": [{"name": "Accept", "value": "application/json"}],
                    "queryString": [],
                },
                "response": {
                    "status": 200,
                    "headers": [{"name": "Content-Type", "value": "application/json"}],
                    "content": {"mimeType": "application/json", "text": json.dumps(body)},
                },
            }
            for product_id, body in [
                (10, {"id": 10, "name": "Desk lamp", "discount": None}),
                (11, {"id": 11, "name": "Floor lamp", "discount": 10.0, "description": "Tall"}),
            ]
        ],
    }
}


@pytest.fixture(scope="session")
def provider_v1() -> Iterator[str]:
    """product-service v1 on a free 127.0.0.1 port."""
    with BackgroundServer(create_app("v1")) as server:
        yield server.url


@pytest.fixture(scope="session")
def provider_v2() -> Iterator[str]:
    """product-service v2 (breaking change) on a free 127.0.0.1 port."""
    with BackgroundServer(create_app("v2")) as server:
        yield server.url


@pytest.fixture()
def har_file(tmp_path: Path) -> Path:
    path = tmp_path / "traffic.har"
    path.write_text(json.dumps(HAR), encoding="utf-8")
    return path
