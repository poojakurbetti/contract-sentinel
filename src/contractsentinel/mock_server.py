"""Consumer-side mock server.

The mock answers requests with the examples from a contract, so consumer code
can be tested without the real provider. It also keeps a ledger of what was
called, so a test can fail when the consumer never makes a call the contract
promises (an *unused* interaction) or makes a call the contract does not
describe (an *unmatched* call)::

    with MockServer(Contract.load("contracts/web-shop.yaml")) as mock:
        client = ProductClient(mock.url)
        client.get_product(10)
        mock.assert_all_used()

Admin endpoints (all JSON): ``GET /__contractsentinel/health``, ``GET /__contractsentinel/report``,
``POST /__contractsentinel/reset``, ``POST /__contractsentinel/state`` with
``{"states": [...]}``, ``GET /__contractsentinel/interactions``.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import matchers
from ._server import BackgroundServer
from .contract import Contract, Interaction, load_contracts
from .http_match import is_json_content_type, match_request, normalise_headers, parse_body
from .matchers import MISSING, Mismatch

__all__ = ["ADMIN_PREFIX", "STATE_HEADER", "MockApp", "MockLedger", "MockReport", "MockServer", "create_mock_app"]

ADMIN_PREFIX = "/__contractsentinel"
STATE_HEADER = "X-ContractSentinel-State"

_CORS_METHODS = "GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS"


# ---------------------------------------------------------------------------
# Report and ledger
# ---------------------------------------------------------------------------


@dataclass
class MockReport:
    """What the consumer did against the mock: used and unused interactions, and unmatched calls."""

    used: list[str]
    unused: list[str]
    unmatched: list[dict[str, Any]]

    @property
    def ok(self) -> bool:
        return not self.unused and not self.unmatched

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "used": list(self.used), "unused": list(self.unused), "unmatched": list(self.unmatched)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MockReport:
        return cls(list(data.get("used") or []), list(data.get("unused") or []), list(data.get("unmatched") or []))

    def to_text(self) -> str:
        lines = [
            f"Mock report: {'OK' if self.ok else 'FAIL'} - {len(self.used)} used, "
            f"{len(self.unused)} unused, {len(self.unmatched)} unmatched call(s)"
        ]
        if self.used:
            lines.append("  used:      " + ", ".join(self.used))
        for item in self.unused:
            lines.append(f"  UNUSED:    {item}  (the consumer never made this call)")
        for call in self.unmatched:
            lines.extend("  " + line for line in _describe_unmatched(call))
        return "\n".join(lines)

    def to_markdown(self) -> str:
        lines = [
            f"### Mock report: {'PASS' if self.ok else 'FAIL'}",
            "",
            f"{len(self.used)} used, {len(self.unused)} unused, {len(self.unmatched)} unmatched call(s)",
            "",
        ]
        if self.used:
            lines.append("**Used:** " + ", ".join(f"`{u}`" for u in self.used))
            lines.append("")
        if self.unused:
            lines.append("**Unused interactions** (the consumer never made these calls):")
            lines.extend(f"- `{u}`" for u in self.unused)
            lines.append("")
        if self.unmatched:
            lines.append("**Unmatched calls** (the contract does not describe them):")
            for call in self.unmatched:
                described = _describe_unmatched(call)
                lines.append(f"- `{described[0].removeprefix('UNMATCHED: ')}`")
                lines.extend(f"  - {line.strip()}" for line in described[1:])
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"


def _describe_unmatched(call: dict[str, Any]) -> list[str]:
    request = call.get("request") or {}
    target = f"{request.get('method', '?')} {request.get('path', '?')}"
    if request.get("query"):
        target += "?" + "&".join(f"{k}={v}" for k, vs in request["query"].items() for v in vs)
    lines = [f"UNMATCHED: {target}"]
    closest = call.get("closest")
    if closest:
        lines.append(f"   closest interaction: {closest.get('id')}")
        for mismatch in closest.get("mismatches", []):
            lines.append("     " + _mismatch_line(mismatch))
    return lines


def _mismatch_line(mismatch: dict[str, Any]) -> str:
    text = f"{mismatch.get('path')}: {mismatch.get('message')}"
    if mismatch.get("expected"):
        text += f" (expected {mismatch['expected']}, got {mismatch.get('actual')!r})"
    return text


class MockLedger:
    """Thread-safe record of calls to the mock and of the active provider states."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._used: list[str] = []
        self._counts: dict[str, int] = {}
        self._unmatched: list[dict[str, Any]] = []
        self._calls: list[dict[str, Any]] = []
        self._states: list[str] = []

    def record_match(self, interaction_id: str, request: dict[str, Any]) -> None:
        with self._lock:
            if interaction_id not in self._counts:
                self._used.append(interaction_id)
            self._counts[interaction_id] = self._counts.get(interaction_id, 0) + 1
            self._calls.append({"request": request, "matched": interaction_id})

    def record_unmatched(self, request: dict[str, Any], closest: dict[str, Any] | None) -> None:
        with self._lock:
            entry = {"request": request, "closest": closest}
            self._unmatched.append(entry)
            self._calls.append({"request": request, "matched": None})

    def set_states(self, states: Iterable[str]) -> None:
        with self._lock:
            self._states = [str(s) for s in states]

    @property
    def active_states(self) -> list[str]:
        with self._lock:
            return list(self._states)

    @property
    def used(self) -> list[str]:
        with self._lock:
            return list(self._used)

    @property
    def unmatched(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._unmatched)

    @property
    def calls(self) -> list[dict[str, Any]]:
        """Every request in arrival order, with the id it matched (or None)."""
        with self._lock:
            return list(self._calls)

    def call_count(self, interaction_id: str) -> int:
        with self._lock:
            return self._counts.get(interaction_id, 0)

    def reset(self) -> None:
        """Forget all calls and clear the active states."""
        with self._lock:
            self._used.clear()
            self._counts.clear()
            self._unmatched.clear()
            self._calls.clear()
            self._states.clear()


# ---------------------------------------------------------------------------
# The ASGI app
# ---------------------------------------------------------------------------


@dataclass
class _Entry:
    label: str
    contract: Contract
    interaction: Interaction
    index: int
    states: list[str] = field(default_factory=list)


def _as_contracts(contracts: Contract | Iterable[Contract] | str | Path) -> list[Contract]:
    if isinstance(contracts, Contract):
        return [contracts]
    if isinstance(contracts, (str, Path)):
        return load_contracts(contracts)
    result: list[Contract] = []
    for item in contracts:
        result.extend(_as_contracts(item))
    return result


def _parse_state_header(value: str) -> list[str]:
    return [part.strip() for part in value.split(";") if part.strip()]


class MockApp:
    """ASGI app that serves the contracts' examples and records every call in ``ledger``."""

    def __init__(self, contracts: Contract | Iterable[Contract] | str | Path, *, cors: bool | str = False) -> None:
        self.contracts = _as_contracts(contracts)
        self.cors = cors  # True = allow any origin; a string = allow only that origin
        self.ledger = MockLedger()
        ids = [i.id for c in self.contracts for i in c.interactions]
        duplicated = {i for i in ids if ids.count(i) > 1}
        self._entries: list[_Entry] = []
        seen: set[str] = set()
        for contract in self.contracts:
            for interaction in contract.interactions:
                label = interaction.id if interaction.id not in duplicated else f"{contract.provider}/{interaction.id}"
                base, n = label, 2
                while label in seen:
                    label, n = f"{base}-{n}", n + 1
                seen.add(label)
                self._entries.append(
                    _Entry(label, contract, interaction, len(self._entries), [s.name for s in interaction.given])
                )

    @property
    def interaction_ids(self) -> list[str]:
        """Report labels of every HTTP interaction, in file order."""
        return [e.label for e in self._entries]

    def report(self) -> MockReport:
        used = self.ledger.used
        unused = [label for label in self.interaction_ids if label not in used]
        return MockReport(used=used, unused=unused, unmatched=self.ledger.unmatched)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        request = Request(scope, receive)
        try:
            if request.url.path == ADMIN_PREFIX or request.url.path.startswith(ADMIN_PREFIX + "/"):
                response = await self._admin(request)
            else:
                response = await self._serve(request)
        except Exception as exc:  # the mock must never take the consumer's test run down with it
            response = JSONResponse(
                {"error": f"mock server error: {type(exc).__name__}: {exc}", "path": request.url.path},
                status_code=500,
            )
        if self.cors:
            response.headers.update(self._cors_headers(request))
        await response(scope, receive, send)

    def _cors_headers(self, request: Request) -> dict[str, str]:
        # echo the caller's origin (so credentialed browser requests work) unless one origin is configured
        allowed = self.cors if isinstance(self.cors, str) else request.headers.get("origin") or "*"
        headers = {
            "Access-Control-Allow-Origin": allowed,
            "Access-Control-Allow-Methods": _CORS_METHODS,
            "Access-Control-Allow-Headers": request.headers.get("access-control-request-headers") or "*",
            "Access-Control-Expose-Headers": "*",
            "Access-Control-Max-Age": "600",
        }
        if allowed != "*":
            headers["Access-Control-Allow-Credentials"] = "true"
            headers["Vary"] = "Origin"
        return headers

    # -- admin -------------------------------------------------------------

    async def _admin(self, request: Request) -> Response:
        action = request.url.path[len(ADMIN_PREFIX) :].strip("/")
        method = request.method.upper()
        if action == "health" and method == "GET":
            return JSONResponse({"status": "ok", "interactions": len(self._entries)})
        if action == "report" and method == "GET":
            return JSONResponse(self.report().to_dict())
        if action == "reset" and method == "POST":
            self.ledger.reset()
            return JSONResponse({"ok": True})
        if action == "state" and method == "GET":
            return JSONResponse({"states": self.ledger.active_states})
        if action == "state" and method == "POST":
            raw = await request.body()
            try:
                data = json.loads(raw or b"{}")
            except ValueError:
                return JSONResponse({"error": "body must be JSON like {\"states\": [\"name\"]}"}, status_code=400)
            states = data.get("states", data.get("state", [])) if isinstance(data, dict) else data
            if isinstance(states, str):
                states = [states]
            if not isinstance(states, list) or not all(isinstance(s, str) for s in states):
                return JSONResponse({"error": "'states' must be a list of state names"}, status_code=400)
            self.ledger.set_states(states)
            return JSONResponse({"states": states})
        if action == "interactions" and method == "GET":
            return JSONResponse({"interactions": [self._describe_entry(e) for e in self._entries]})
        return JSONResponse(
            {
                "error": f"unknown admin endpoint {method} {request.url.path}",
                "endpoints": [
                    f"GET {ADMIN_PREFIX}/health",
                    f"GET {ADMIN_PREFIX}/report",
                    f"POST {ADMIN_PREFIX}/reset",
                    f"POST {ADMIN_PREFIX}/state",
                    f"GET {ADMIN_PREFIX}/interactions",
                ],
            },
            status_code=404,
        )

    @staticmethod
    def _describe_entry(entry: _Entry) -> dict[str, Any]:
        interaction = entry.interaction
        return {
            "id": entry.label,
            "description": interaction.description,
            "consumer": entry.contract.consumer,
            "provider": entry.contract.provider,
            "given": [s.to_dict() for s in interaction.given],
            "method": interaction.request.method,
            "path": interaction.request.example_path,
            "request": interaction.request.to_dict(),
            "status": interaction.response.status,
        }

    # -- matching ----------------------------------------------------------

    async def _serve(self, request: Request) -> Response:
        raw = await request.body()
        headers = normalise_headers(request.headers)
        body = parse_body(raw, headers.get("content-type"))
        query = parse_qs(request.url.query, keep_blank_values=True)
        summary = {
            "method": request.method.upper(),
            "path": request.url.path,
            "query": query,
            "headers": headers,
        }
        if body is not MISSING:
            summary["body"] = body

        is_preflight = request.method.upper() == "OPTIONS" and "access-control-request-method" in headers
        if self.cors and is_preflight and not any(e.interaction.request.method == "OPTIONS" for e in self._entries):
            return Response(status_code=204)  # CORS preflight from a browser-based consumer

        header_states = headers.get(STATE_HEADER.lower())
        active = set(_parse_state_header(header_states)) if header_states is not None else set(self.ledger.active_states)

        candidates: list[_Entry] = []
        scored: list[tuple[tuple[int, int, int], int, _Entry, list[Mismatch]]] = []
        for index, entry in enumerate(self._entries):
            found = match_request(
                entry.interaction.request,
                method=request.method,
                path=request.url.path,
                query=query,
                headers=headers,
                body=body,
            )
            if not found:
                candidates.append(entry)
            else:
                method_off = any(m.path == "$.method" for m in found)
                path_off = any(m.path == "$.path" for m in found)
                scored.append(((int(method_off), int(path_off), len(found)), index, entry, found))

        if candidates:
            chosen = self._choose(candidates, active)
            self.ledger.record_match(chosen.label, summary)
            return self._respond(chosen.interaction)

        closest: dict[str, Any] | None = None
        if scored:
            _, _, entry, found = min(scored, key=lambda item: (item[0], item[1]))
            closest = {
                "id": entry.label,
                "description": entry.interaction.description,
                "mismatches": [m.to_dict() for m in found],
            }
        self.ledger.record_unmatched(summary, closest)
        payload = {"error": "no interaction matched", "request": summary, "closest": closest}
        return JSONResponse(payload, status_code=500)

    def _choose(self, candidates: list[_Entry], active: set[str]) -> _Entry:
        """Pick one of several matching interactions.

        Ranking: (1) all ``given`` states active; (2) a literal path beats a
        matcher path; (3) the more specific request wins (more query/header
        expectations, a body expectation); (4) file order.
        """
        if len(candidates) == 1:
            return candidates[0]

        def rank(entry: _Entry) -> tuple[int, int, int, int]:
            request = entry.interaction.request
            all_active = all(s in active for s in entry.states)
            literal_path = not matchers.is_matcher(request.path)
            specificity = len(request.query) + len(request.headers) + (0 if request.body is MISSING else 1)
            return (0 if all_active else 1, 0 if literal_path else 1, -specificity, entry.index)

        return min(candidates, key=rank)

    @staticmethod
    def _respond(interaction: Interaction) -> Response:
        response = interaction.response
        headers: dict[str, str] = {}
        for name, spec in response.headers.items():
            if matchers.is_optional(spec) and "$example" not in spec:
                continue
            value = matchers.example_of(spec)
            headers[name] = ("true" if value else "false") if isinstance(value, bool) else str(value)
        content_type = next((v for k, v in headers.items() if k.lower() == "content-type"), None)
        body = response.example_body()
        if body is MISSING:
            return Response(status_code=response.status, headers=headers)
        if content_type is None:
            headers["Content-Type"] = "application/json"
            content: bytes = json.dumps(body).encode()
        elif isinstance(body, str) and not is_json_content_type(content_type):
            content = body.encode()
        else:
            content = json.dumps(body).encode()
        return Response(content=content, status_code=response.status, headers=headers)


def create_mock_app(contracts: Contract | Iterable[Contract] | str | Path, *, cors: bool | str = False) -> MockApp:
    """Build the mock ASGI app for one or more contracts (or a contract file or directory).

    ``cors=True`` answers browser preflight requests and adds ``Access-Control-Allow-*``
    headers for any origin; a string allows only that origin.
    """
    return MockApp(contracts, cors=cors)


# ---------------------------------------------------------------------------
# Running it
# ---------------------------------------------------------------------------


class MockServer:
    """Run the mock on ``http://127.0.0.1:<port>`` in a background thread.

    >>> with MockServer(contract) as mock:
    ...     httpx.get(mock.url + "/products/10")
    ...     mock.assert_all_used()
    """

    def __init__(
        self,
        contracts: Contract | Iterable[Contract] | str | Path,
        port: int | None = None,
        *,
        host: str = "127.0.0.1",
        cors: bool | str = False,
    ) -> None:
        self.app = create_mock_app(contracts, cors=cors)
        self._server = BackgroundServer(self.app, host=host, port=port)

    @property
    def url(self) -> str:
        return self._server.url

    @property
    def port(self) -> int:
        return self._server.port

    @property
    def ledger(self) -> MockLedger:
        return self.app.ledger

    def start(self) -> MockServer:
        self._server.start()
        return self

    def stop(self) -> None:
        self._server.stop()

    def report(self) -> MockReport:
        return self.app.report()

    def assert_all_used(self) -> None:
        """Raise ``AssertionError`` if any interaction was never called or any call matched nothing."""
        report = self.report()
        if not report.ok:
            raise AssertionError("contract mock check failed\n" + report.to_text())

    def set_states(self, states: Iterable[str]) -> None:
        """Set the active provider states used to choose between interactions that match the same request."""
        self.app.ledger.set_states(list(states))

    def reset(self) -> None:
        """Forget recorded calls and active states (e.g. between tests)."""
        self.app.ledger.reset()

    def __enter__(self) -> MockServer:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()
