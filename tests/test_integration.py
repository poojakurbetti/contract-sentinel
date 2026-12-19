"""Integration tests: behaviour that spans modules."""

from __future__ import annotations

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

import contractsentinel
from contractsentinel import Contract, ProviderVerifier
from contractsentinel._server import BackgroundServer
from contractsentinel.matchers import Mismatch
from contractsentinel.verifier import collapse_mismatches


def test_public_api_is_importable_from_the_package():
    for name in contractsentinel.__all__:
        assert getattr(contractsentinel, name) is not None, name


def test_collapse_groups_identical_array_item_problems():
    mismatches = [
        Mismatch("$.body.items[0].price", "required field is missing", "number", None, "required"),
        Mismatch("$.body.items[1].price", "required field is missing", "number", None, "required"),
        Mismatch("$.body.items[1].currency", "value is not one of the allowed values", "enum", "JPY", "enum"),
    ]
    grouped = collapse_mismatches(mismatches)
    assert [(m.path, count) for m, count in grouped] == [
        ("$.body.items[*].price", 2),
        ("$.body.items[1].currency", 1),
    ]


def _provider(status: int, body: dict) -> Starlette:
    async def handler(request):
        return JSONResponse(body, status_code=status)

    return Starlette(routes=[Route("/things", handler, methods=["POST"])])


CONTRACT = Contract.from_dict(
    {
        "consumer": "c",
        "provider": "p",
        "interactions": [
            {
                "id": "create",
                "request": {"method": "POST", "path": "/things", "body": {"name": {"$type": "string", "$example": "x"}}},
                "response": {
                    "status": 201,
                    "body": {"id": {"$type": "integer"}, "name": {"$type": "string"}},
                },
            }
        ],
    }
)


def test_status_mismatch_does_not_cascade_into_body_noise():
    with BackgroundServer(_provider(422, {"error": "invalid", "details": ["name too short"]})) as server:
        report = ProviderVerifier(server.url).verify(CONTRACT)
    result = report.results[0]
    assert not result.passed
    assert [m.path for m in result.mismatches] == ["$.status"]
    text = report.to_text()
    assert "status code differs" in text and "name too short" in text


def test_body_is_still_checked_when_status_matches():
    with BackgroundServer(_provider(201, {"id": "not-a-number"})) as server:
        report = ProviderVerifier(server.url).verify(CONTRACT)
    paths = sorted(m.path for m in report.results[0].mismatches)
    assert paths == ["$.body.id", "$.body.name"]
