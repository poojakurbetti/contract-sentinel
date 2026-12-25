"""The broker's REST API (Starlette), on top of :class:`~contractsentinel.broker.store.BrokerStore`.

Every response is JSON (except the read-only HTML page at ``/``). Invalid input is a 400
naming the field, a version conflict a 409, a missing resource or unknown route a 404,
and an unexpected failure a 500 with no traceback. With a token, every endpoint except
``GET /health`` needs ``Authorization: Bearer <token>``.
"""

from __future__ import annotations

import hmac
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import unquote

import yaml
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from .. import __version__
from ..contract import Contract, ContractError
from .page import HEADERS, render_page
from .store import BrokerConflictError, BrokerError, BrokerInputError, BrokerStore
from .webhooks import CONTRACT_CHANGED, VERIFICATION_RECORDED, WebhookSender

__all__ = ["create_broker_app"]

log = logging.getLogger("contractsentinel.broker")
Handler = Callable[[Request], Awaitable[Response]]
_CONTRACT_EVENT = ("consumer", "provider", "version", "content_hash", "created_at")
_VERIFICATION_EVENT = (
    "consumer", "provider", "provider_version", "branch", "content_hash", "success", "created_at",
)  # fmt: skip


class _BadRequest(Exception):
    """Invalid input; becomes a 400."""


class _NotFound(Exception):
    """A missing resource; becomes a 404."""


def _error(status: int, message: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": message, **extra}, status_code=status)


async def _json_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        raise _BadRequest("request body must be a JSON object")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise _BadRequest(f"request body is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise _BadRequest("request body must be a JSON object")
    return data


def _string(data: dict[str, Any], name: str, *, required: bool = True) -> str | None:
    value = data.get(name)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise _BadRequest(f"field '{name}' is required")
        return None
    if not isinstance(value, str):
        raise _BadRequest(f"field '{name}' must be a string, got {type(value).__name__}")
    return value.strip()


def _query(request: Request, name: str, *, required: bool = True) -> str | None:
    value = request.query_params.get(name)
    if value is None or not value.strip():
        if required:
            raise _BadRequest(f"query parameter '{name}' is required")
        return None
    return value.strip()


def _path_names(request: Request, prefix: str, count: int) -> list[str]:
    """The ``count`` names after ``prefix`` in the URL; the last one may contain plain slashes.

    Read from the undecoded path, so names such as ``@scope/app`` (sent as ``%40scope%2Fapp``) stay whole.
    """
    raw = request.scope.get("raw_path")
    path = raw.decode("latin-1") if raw else request.url.path
    names = path.partition(prefix)[2].split("/", count - 1)
    if len(names) < count or not all(names):
        raise _NotFound(f"no such endpoint: {request.method} {request.url.path}")
    return [unquote(name) for name in names]


def create_broker_app(store: BrokerStore, token: str | None = None, *, webhooks: WebhookSender | None = None) -> Starlette:
    """Build the broker's ASGI app around ``store``. Serve it with uvicorn or ``BackgroundServer``.

    ``webhooks`` is told about changed contracts and recorded verifications, and closed on shutdown.
    """
    expected = f"Bearer {token}".encode() if token else None

    def notify(event: str, data: dict[str, Any]) -> None:
        if webhooks is None:
            return
        try:
            webhooks.send(event, data)
        except Exception as exc:  # the result is already stored; a webhook problem must not fail the request
            log.warning("webhook %s could not be queued (%s)", event, type(exc).__name__)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        yield
        if webhooks is not None:
            await run_in_threadpool(webhooks.close)

    def authorised(request: Request) -> bool:
        if expected is None:
            return True
        given = request.headers.get("authorization", "").encode()
        return hmac.compare_digest(given, expected)

    def endpoint(handler: Handler, *, public: bool = False) -> Handler:
        async def wrapped(request: Request) -> Response:
            if not public and not authorised(request):
                return JSONResponse(
                    {"error": "missing or invalid bearer token (send 'Authorization: Bearer <token>')"},
                    status_code=401,
                    headers={"WWW-Authenticate": 'Bearer realm="contractsentinel"'},
                )
            try:
                return await handler(request)
            except _BadRequest as exc:
                return _error(400, str(exc))
            except _NotFound as exc:
                return _error(404, str(exc))
            except BrokerConflictError as exc:
                return _error(409, str(exc))
            except (BrokerInputError, ContractError) as exc:
                return _error(400, str(exc))
            except BrokerError as exc:
                return _error(500, str(exc))
            except Exception as exc:  # never leak a traceback to clients
                log.exception("broker request failed: %s %s", request.method, request.url.path)
                return _error(500, f"internal broker error ({type(exc).__name__})")

        wrapped.__name__ = handler.__name__
        return wrapped

    async def health(request: Request) -> Response:
        return JSONResponse({"status": "ok", "version": __version__})

    async def overview(request: Request) -> Response:
        pacticipants = await run_in_threadpool(store.pacticipants)
        pairs = await run_in_threadpool(store.pairs)
        deployments = await run_in_threadpool(store.deployments)
        return HTMLResponse(render_page(pacticipants, pairs, deployments), headers=HEADERS)

    async def publish_contract(request: Request) -> Response:
        data = await _json_body(request)
        raw = data.get("contract")
        if raw is None:
            raise _BadRequest("field 'contract' is required")
        try:
            if isinstance(raw, str):
                contract = Contract.loads(raw)
            elif isinstance(raw, dict):
                contract = Contract.from_dict(raw)
            else:
                raise _BadRequest("field 'contract' must be an object or YAML/JSON text")
        except ContractError as exc:
            raise _BadRequest(f"field 'contract' is not a valid contract: {exc}") from exc
        version = _string(data, "version")
        branch = _string(data, "branch", required=False)
        result = await run_in_threadpool(store.publish_contract, contract, version, branch)
        if result["content_changed"]:
            # the branch of this publication, also when the version was first published from another one
            notify(CONTRACT_CHANGED, {**{k: result[k] for k in _CONTRACT_EVENT}, "branch": branch or result["branch"]})
        return JSONResponse(result, status_code=201 if result["created"] else 200)

    async def get_contract(request: Request) -> Response:
        consumer, provider, version = _path_names(request, "/contracts/", 3)
        contract = await run_in_threadpool(store.get_contract, consumer, provider, version)
        if contract is None:
            raise _NotFound(f"no contract from {consumer} {version} with {provider}")
        return JSONResponse(contract.to_dict())

    async def contracts_for_verification(request: Request) -> Response:
        branches: list[str] = []
        for value in request.query_params.getlist("branch"):
            branches += [b.strip() for b in value.split(",") if b.strip()]
        provider = request.path_params["provider"]
        items = await run_in_threadpool(store.contracts_for_verification, provider, tuple(branches or ["main"]))
        return JSONResponse({"provider": provider, "contracts": [i.to_dict() for i in items]})

    async def record_verification(request: Request) -> Response:
        data = await _json_body(request)
        success = data.get("success")
        if not isinstance(success, bool):
            raise _BadRequest("field 'success' is required and must be true or false")
        results = data.get("results")
        if results is not None and not isinstance(results, dict):
            raise _BadRequest("field 'results' must be an object")
        fields = {
            "provider": _string(data, "provider"),
            "provider_version": _string(data, "provider_version"),
            "consumer": _string(data, "consumer"),
            "content_hash": _string(data, "content_hash"),
            "branch": _string(data, "branch", required=False),
        }
        result = await run_in_threadpool(lambda: store.record_verification(success=success, results=results, **fields))
        notify(VERIFICATION_RECORDED, {k: result[k] for k in _VERIFICATION_EVENT})
        return JSONResponse(result, status_code=201)

    async def record_deployment(request: Request) -> Response:
        data = await _json_body(request)
        args = (_string(data, "pacticipant"), _string(data, "version"), _string(data, "environment"))
        result = await run_in_threadpool(store.record_deployment, *args)
        return JSONResponse(result, status_code=201)

    async def deployed_version(request: Request) -> Response:
        pacticipant, environment = _query(request, "pacticipant"), _query(request, "environment")
        version = await run_in_threadpool(store.deployed_version, pacticipant, environment)
        return JSONResponse({"pacticipant": pacticipant, "environment": environment, "version": version})

    async def publish_spec(request: Request) -> Response:
        data = await _json_body(request)
        spec = data.get("spec")
        if spec is None:
            raise _BadRequest("field 'spec' is required")
        if isinstance(spec, str):
            try:
                spec = yaml.safe_load(spec)
            except yaml.YAMLError as exc:
                raise _BadRequest(f"field 'spec' is not valid YAML/JSON: {exc}") from exc
        if not isinstance(spec, dict):
            raise _BadRequest("field 'spec' must be an OpenAPI document (object or YAML/JSON text)")
        provider, version = _string(data, "provider"), _string(data, "version")
        branch = _string(data, "branch", required=False)
        result = await run_in_threadpool(store.publish_spec, provider, version, spec, branch)
        return JSONResponse(result, status_code=201 if result["created"] else 200)

    async def get_spec(request: Request) -> Response:
        provider, version = _path_names(request, "/specs/", 2)
        spec = await run_in_threadpool(store.get_spec, provider, version)
        if spec is None:
            raise _NotFound(f"no OpenAPI spec published for {provider} {version}")
        return JSONResponse(spec)

    async def can_i_deploy(request: Request) -> Response:
        args = (_query(request, "pacticipant"), _query(request, "version"), _query(request, "environment"))
        decision = await run_in_threadpool(store.can_i_deploy, *args)
        return JSONResponse(decision.to_dict())

    async def matrix(request: Request) -> Response:
        consumer = _query(request, "consumer", required=False)
        provider = _query(request, "provider", required=False)
        rows = await run_in_threadpool(store.matrix, consumer, provider)
        return JSONResponse({"matrix": rows})

    async def pacticipants(request: Request) -> Response:
        return JSONResponse({"pacticipants": await run_in_threadpool(store.pacticipants)})

    async def http_error(request: Request, exc: Exception) -> Response:
        status = exc.status_code if isinstance(exc, HTTPException) else 500
        if status == 404:
            return _error(404, f"no such endpoint: {request.method} {request.url.path}")
        if status == 405:
            return _error(405, f"method {request.method} is not allowed on {request.url.path}")
        detail = exc.detail if isinstance(exc, HTTPException) else "internal broker error"
        return _error(status, str(detail))

    async def server_error(request: Request, exc: Exception) -> Response:
        log.exception("unhandled broker error", exc_info=exc)
        return _error(500, f"internal broker error ({type(exc).__name__})")

    routes = [
        Route("/health", endpoint(health, public=True), methods=["GET"]),
        Route("/", endpoint(overview), methods=["GET"]),
        Route("/contracts", endpoint(publish_contract), methods=["POST"]),
        Route("/contracts/{names:path}", endpoint(get_contract), methods=["GET"]),
        Route("/providers/{provider:path}/contracts-for-verification", endpoint(contracts_for_verification), methods=["GET"]),
        Route("/verifications", endpoint(record_verification), methods=["POST"]),
        Route("/deployments", endpoint(record_deployment), methods=["POST"]),
        Route("/deployed-version", endpoint(deployed_version), methods=["GET"]),
        Route("/specs", endpoint(publish_spec), methods=["POST"]),
        Route("/specs/{names:path}", endpoint(get_spec), methods=["GET"]),
        Route("/can-i-deploy", endpoint(can_i_deploy), methods=["GET"]),
        Route("/matrix", endpoint(matrix), methods=["GET"]),
        Route("/pacticipants", endpoint(pacticipants), methods=["GET"]),
    ]
    app = Starlette(routes=routes, lifespan=lifespan, exception_handlers={HTTPException: http_error, Exception: server_error})
    app.state.store = store
    return app
