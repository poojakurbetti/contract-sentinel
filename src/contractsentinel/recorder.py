"""Record contracts from real traffic instead of writing them by hand.

Two sources:

* :class:`RecordingProxy`, a reverse proxy. Point the consumer at it, and it
  forwards every request to the real provider, returns the real response and
  keeps a copy of the exchange;
* :func:`record_from_har`, which reads a HAR file exported from browser dev
  tools, a proxy such as mitmproxy or Charles, or an API client.

Exchanges are grouped by method, path template and status. Paths with numeric
or UUID segments become regex matchers (``/products/10`` ->
``{$regex: "^/products/\\d+$", $example: /products/10}``) and bodies are
inferred from every sample with :func:`contractsentinel.matchers.infer_spec`, so a
field missing from some responses becomes ``$optional`` and a field seen as
null becomes ``$nullable``.

Telling responses on the same path apart (for example a 200 and a 404 for
``/products/{id}``):

* **automatically:** when one path pattern answered with different statuses, the
  main success case keeps the pattern and every other case gets the exact paths
  that produced it (``/products/999`` -> 404). Exact paths win over patterns in
  the mock, so ``/products/999`` gets the 404 and any other id gets the 200;
* **explicitly:** send ``X-ContractSentinel-State: product does not exist`` with a
  request while recording. It becomes the interaction's provider state (``given``)
  and is never forwarded to the real service. Use it when the *same* path answers
  differently depending on data, which the recorder reports as a warning.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import matchers
from .contract import Contract, ContractError, HttpRequest, HttpResponse, Interaction, ProviderState
from .http_match import media_type, normalise_headers, parse_body
from .matchers import MISSING

__all__ = [
    "STATE_HEADER",
    "Exchange",
    "RecordingProxy",
    "build_contract_from_exchanges",
    "parse_states",
    "path_template",
    "record_from_har",
]

STATE_HEADER = "x-contractsentinel-state"
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_UUID_PATTERN = "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)


@dataclass
class Exchange:
    """One observed request/response pair. Header names are lower-case; bodies are decoded."""

    method: str
    path: str
    query: dict[str, list[str]] = field(default_factory=dict)
    request_headers: dict[str, str] = field(default_factory=dict)
    request_body: Any = MISSING
    status: int = 200
    response_headers: dict[str, str] = field(default_factory=dict)
    response_body: Any = MISSING
    states: tuple[str, ...] = ()  # from the X-ContractSentinel-State header, if the consumer sent one

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe view; absent bodies are left out."""
        data: dict[str, Any] = {
            "method": self.method,
            "path": self.path,
            "query": self.query,
            "request_headers": self.request_headers,
            "status": self.status,
            "response_headers": self.response_headers,
        }
        if self.states:
            data["states"] = list(self.states)
        if self.request_body is not MISSING:
            data["request_body"] = self.request_body
        if self.response_body is not MISSING:
            data["response_body"] = self.response_body
        return data


# ---------------------------------------------------------------------------
# Recording reverse proxy
# ---------------------------------------------------------------------------


class RecordingProxy:
    """Reverse proxy that forwards to ``upstream`` and records every exchange.

    >>> proxy = RecordingProxy("http://127.0.0.1:8000", "web-shop", "product-service")
    >>> with BackgroundServer(proxy.app) as server:   # point the consumer at server.url
    ...     run_consumer_tests(server.url)
    >>> proxy.build_contract().dump("contracts/web-shop--product-service.yaml")
    """

    def __init__(self, upstream: str, consumer: str, provider: str, *, timeout: float = 30.0) -> None:
        if urlsplit(upstream).scheme not in ("http", "https"):
            raise ValueError(f"upstream must be an http:// or https:// URL, got {upstream!r}")
        self.upstream = upstream.rstrip("/")
        self.consumer = consumer
        self.provider = provider
        self.timeout = timeout
        self._lock = threading.Lock()
        self._exchanges: list[Exchange] = []

    @property
    def exchanges(self) -> list[Exchange]:
        """A copy of the exchanges recorded so far, in arrival order."""
        with self._lock:
            return list(self._exchanges)

    def clear(self) -> None:
        """Forget every recorded exchange."""
        with self._lock:
            self._exchanges.clear()

    def build_contract(self) -> Contract:
        """Infer a contract from everything recorded so far."""
        contract = build_contract_from_exchanges(self.exchanges, self.consumer, self.provider)
        contract.metadata = {"source": "recorded", "upstream": self.upstream}
        return contract

    @property
    def app(self) -> RecordingProxy:
        """The ASGI app (the proxy object itself is callable as ASGI)."""
        return self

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
        response = await self._forward(Request(scope, receive))
        await response(scope, receive, send)

    async def _forward(self, request: Request) -> Response:
        raw_body = await request.body()
        path = request.url.path
        target = self.upstream + path + (f"?{request.url.query}" if request.url.query else "")
        forward_headers = [
            (k, v)
            for k, v in request.headers.items()
            if k.lower() not in _HOP_BY_HOP and k.lower() not in ("host", "content-length", "accept-encoding", STATE_HEADER)
        ]
        try:
            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=False) as client:
                upstream = await client.request(request.method, target, headers=forward_headers, content=raw_body)
        except httpx.TimeoutException:
            return JSONResponse(
                {"error": f"upstream {self.upstream} did not respond within {self.timeout}s", "path": path},
                status_code=504,
            )
        except httpx.HTTPError as exc:
            return JSONResponse(
                {"error": f"upstream not reachable at {self.upstream} ({type(exc).__name__}: {exc})", "path": path},
                status_code=502,
            )

        request_headers = normalise_headers(request.headers)
        states = parse_states(request_headers.pop(STATE_HEADER, None))
        response_headers = normalise_headers(upstream.headers)
        exchange = Exchange(
            method=request.method.upper(),
            path=path,
            query=parse_qs(request.url.query, keep_blank_values=True),
            request_headers=request_headers,
            request_body=parse_body(raw_body, request_headers.get("content-type")),
            status=upstream.status_code,
            response_headers=response_headers,
            response_body=parse_body(upstream.content, response_headers.get("content-type")),
            states=states,
        )
        with self._lock:
            self._exchanges.append(exchange)

        response = Response(content=upstream.content, status_code=upstream.status_code)
        skip = _HOP_BY_HOP | {"content-length", "content-encoding"}
        response.raw_headers.extend(
            (k.encode("latin-1"), v.encode("latin-1")) for k, v in upstream.headers.multi_items() if k.lower() not in skip
        )
        return response


# ---------------------------------------------------------------------------
# HAR import
# ---------------------------------------------------------------------------


def _load_har(har: str | Path | Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(har, Mapping):
        return har
    if isinstance(har, str) and har.lstrip().startswith(("{", "[")):
        text = har
    else:
        try:
            text = Path(har).read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise ContractError(f"cannot read HAR file {har}: {exc}") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ContractError(f"HAR file is not valid JSON: {exc}") from exc
    if not isinstance(data, Mapping):
        raise ContractError("HAR file must be a JSON object with a 'log' key")
    return data


def _har_headers(items: Any) -> dict[str, str]:
    if not isinstance(items, list):
        return {}
    return normalise_headers([(str(h.get("name", "")), str(h.get("value", ""))) for h in items if isinstance(h, Mapping)])


def _har_content(content: Any) -> tuple[Any, str | None]:
    if not isinstance(content, Mapping):
        return MISSING, None
    mime = content.get("mimeType")
    text = content.get("text")
    if text is None:
        return MISSING, mime
    if content.get("encoding") == "base64":
        try:
            raw = base64.b64decode(str(text), validate=True)
        except (ValueError, binascii.Error):
            return MISSING, mime
    else:
        raw = str(text).encode("utf-8")
    return parse_body(raw, mime), mime


def record_from_har(
    har: str | Path | Mapping[str, Any],
    consumer: str,
    provider: str,
    *,
    base_url: str | None = None,
) -> Contract:
    """Build a contract from a HAR file (path, JSON text or parsed dict).

    With ``base_url`` only entries under it are used and its path prefix is
    removed, so ``https://api.example.com/v1/products/1`` with base URL
    ``https://api.example.com/v1`` becomes ``/products/1``. Failed entries
    (status 0) and CORS preflight requests are skipped. Raises ``ContractError``
    for a malformed HAR or when no entry is usable.
    """
    data = _load_har(har)
    log = data.get("log")
    entries = log.get("entries") if isinstance(log, Mapping) else None
    if not isinstance(entries, list):
        raise ContractError("not a HAR file: missing log.entries")

    base = urlsplit(base_url.rstrip("/")) if base_url else None
    exchanges: list[Exchange] = []
    for entry in entries:
        exchange = _har_exchange(entry, base)
        if exchange is not None:
            exchanges.append(exchange)
    if not exchanges:
        where = f" under {base_url}" if base_url else ""
        raise ContractError(f"no usable HAR entries{where} (found {len(entries)} entries in total)")
    contract = build_contract_from_exchanges(exchanges, consumer, provider)
    contract.metadata = {"source": "har", **({"base_url": base_url} if base_url else {})}
    return contract


def _har_exchange(entry: Any, base: Any) -> Exchange | None:
    if not isinstance(entry, Mapping):
        return None
    req = entry.get("request") if isinstance(entry.get("request"), Mapping) else {}
    res = entry.get("response") if isinstance(entry.get("response"), Mapping) else {}
    parts = urlsplit(str(req.get("url") or ""))
    try:
        status = int(res.get("status") or 0)
    except (TypeError, ValueError):
        status = 0
    if status <= 0 or parts.scheme not in ("http", "https"):
        return None
    path = parts.path or "/"
    if base is not None:
        if (parts.scheme, parts.netloc.lower()) != (base.scheme, base.netloc.lower()):
            return None
        prefix = base.path.rstrip("/")
        if prefix:
            if path != prefix and not path.startswith(prefix + "/"):
                return None
            path = path[len(prefix) :] or "/"
    method = str(req.get("method") or "GET").upper()
    request_headers = _har_headers(req.get("headers"))
    states = parse_states(request_headers.pop(STATE_HEADER, None))
    if method == "OPTIONS" and "access-control-request-method" in request_headers:
        return None  # browser CORS preflight, not part of the API contract
    post = req.get("postData")
    request_body: Any = MISSING
    if isinstance(post, Mapping) and post.get("text") is not None:
        mime = post.get("mimeType") or request_headers.get("content-type")
        request_body = parse_body(str(post["text"]).encode("utf-8"), mime)
    response_body, mime = _har_content(res.get("content"))
    response_headers = _har_headers(res.get("headers"))
    if mime and "content-type" not in response_headers:
        response_headers["content-type"] = str(mime)
    return Exchange(
        method=method,
        path=path,
        query=parse_qs(parts.query, keep_blank_values=True),
        request_headers=request_headers,
        request_body=request_body,
        status=status,
        response_headers=response_headers,
        response_body=response_body,
        states=states,
    )


# ---------------------------------------------------------------------------
# Building the contract
# ---------------------------------------------------------------------------


def path_template(path: str) -> tuple[str, str | None]:
    """``/products/10`` -> (``/products/{id}``, ``^/products/\\d+$``). The regex is None when nothing varies."""
    template: list[str] = []
    pattern: list[str] = []
    templated = False
    for segment in path.split("/"):
        if segment.isdigit():
            template.append("{id}")
            pattern.append(r"\d+")
            templated = True
        elif _UUID_RE.match(segment):
            template.append("{id}")
            pattern.append(_UUID_PATTERN)
            templated = True
        else:
            template.append(segment)
            pattern.append(re.escape(segment))
    text = "/".join(template) or "/"
    return text, ("^" + "/".join(pattern) + "$" if templated else None)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _infer(samples: list[Any]) -> Any:
    return matchers.infer_spec(samples)


def _common_header(header: str, exchanges: list[Exchange], *, request: bool) -> str | None:
    """The header's value when every exchange sends the same one (media type only for Content-Type)."""
    values = []
    for exchange in exchanges:
        headers = exchange.request_headers if request else exchange.response_headers
        value = headers.get(header)
        if value is None:
            return None
        values.append(media_type(value) if header == "content-type" else value.strip())
    return values[0] if values and len(set(values)) == 1 and values[0] else None


def _query_spec(exchanges: list[Exchange]) -> dict[str, Any]:
    names: list[str] = []
    for exchange in exchanges:
        for name in exchange.query:
            if name not in names:
                names.append(name)
    spec: dict[str, Any] = {}
    for name in names:
        observed = [exchange.query.get(name) for exchange in exchanges]
        present = [values for values in observed if values]
        optional = len(present) < len(observed)
        if len(present[0]) > 1:
            spec[name] = list(present[0])  # a repeated parameter
            continue
        singles = [values[0] for values in present]
        if not optional and len(set(singles)) == 1:
            spec[name] = singles[0]
            continue
        if all(v.isdigit() for v in singles):
            item: dict[str, Any] = {"$regex": r"\d+", "$example": singles[0]}
        else:
            item = {"$type": "string", "$example": singles[0]}
        if optional:
            item["$optional"] = True
        spec[name] = item
    return spec


def parse_states(value: str | None) -> tuple[str, ...]:
    """``"a; b"`` -> ``("a", "b")``: the state names a consumer sent in X-ContractSentinel-State."""
    if not value:
        return ()
    return tuple(dict.fromkeys(part.strip() for part in value.split(";") if part.strip()))


_Key = tuple[str, str, int, tuple[str, ...]]  # method, path template, status, provider states


def _build_interaction(key: _Key, group: list[Exchange], interaction_id: str, path_override: Any = None) -> Interaction:
    method, template, status, states = key
    first = group[0]
    _, regex = path_template(first.path)
    if path_override is not None:
        path: Any = path_override
    else:
        path = first.path if regex is None else {"$regex": regex, "$example": first.path}

    request_headers: dict[str, Any] = {}
    for header, label in (("content-type", "Content-Type"), ("accept", "Accept")):
        value = _common_header(header, group, request=True)
        if value:
            request_headers[label] = value
    request_bodies = [e.request_body for e in group if e.request_body is not MISSING]
    response_headers: dict[str, Any] = {}
    content_type = _common_header("content-type", group, request=False)
    if content_type:
        response_headers["Content-Type"] = content_type
    response_bodies = [e.response_body for e in group if e.response_body is not MISSING]

    request = HttpRequest(
        method=method,
        path=path,
        query=_query_spec(group),
        headers=request_headers,
        body=_infer(request_bodies) if request_bodies else MISSING,
    )
    response = HttpResponse(
        status=status,
        headers=response_headers,
        body=_infer(response_bodies) if response_bodies else MISSING,
    )
    samples = f" ({len(group)} samples)" if len(group) > 1 else ""
    when = f" when {' and '.join(states)}" if states else ""
    return Interaction(
        id=interaction_id,
        description=f"{method} {template} returns {status}{when}{samples}",
        request=request,
        response=response,
        given=[ProviderState(name) for name in states],
    )


def _exact_paths(group: list[Exchange]) -> Any:
    """A literal path, or an anchored alternation when the group saw several concrete paths."""
    paths = list(dict.fromkeys(e.path for e in group))
    if len(paths) == 1:
        return paths[0]
    return {"$regex": "^(?:" + "|".join(re.escape(p) for p in paths) + ")$", "$example": paths[0]}


def _primary(keys: list[_Key], groups: dict[_Key, list[Exchange]]) -> _Key | None:
    """The case that keeps the path pattern: the most-seen 2xx response without a provider state."""
    candidates = [k for k in keys if not k[3]]
    if not candidates:
        return None
    return max(candidates, key=lambda k: (200 <= k[2] < 300, len(groups[k]), -keys.index(k)))


def build_contract_from_exchanges(exchanges: Iterable[Exchange], consumer: str, provider: str) -> Contract:
    """Group exchanges by (method, path template, status, provider states) and infer one interaction per group.

    When one path pattern answered with several statuses, the non-primary cases get exact
    paths and are listed first, so the mock tells them apart. Paths that answered
    differently at different times, with no X-ContractSentinel-State to explain why, are
    listed in ``metadata["recording_warnings"]``.
    """
    groups: dict[_Key, list[Exchange]] = {}
    for exchange in exchanges:
        template, _ = path_template(exchange.path)
        key = (exchange.method.upper(), template, int(exchange.status), tuple(exchange.states))
        groups.setdefault(key, []).append(exchange)

    families: dict[tuple[str, str], list[_Key]] = {}
    for key in groups:
        families.setdefault((key[0], key[1]), []).append(key)

    ordered: list[tuple[_Key, Any]] = []
    warnings: list[str] = []
    for (method, _template), keys in families.items():
        templated = path_template(groups[keys[0]][0].path)[1] is not None
        if not templated or len(keys) == 1:
            ordered += [(k, None) for k in keys]
            continue
        primary = _primary(keys, groups)
        exact = [k for k in keys if k != primary and not k[3]]
        stated = [k for k in keys if k[3]]
        ordered += [(k, _exact_paths(groups[k])) for k in exact]
        ordered += [(k, None) for k in stated]
        if primary is not None:
            ordered.append((primary, None))
        for key in exact:
            if primary is None:
                continue
            clash = sorted({e.path for e in groups[key]} & {e.path for e in groups[primary]})
            for path in clash:
                warnings.append(
                    f"{method} {path} answered {primary[2]} and {key[2]} at different times; record it again with "
                    f"'X-ContractSentinel-State: <state>' on those requests so each answer gets a provider state"
                )

    interactions: list[Interaction] = []
    used: set[str] = set()
    for key, path_override in ordered:
        method, template, status, states = key
        words = "root" if template == "/" else template.replace("{", "").replace("}", "")
        base = _slug(f"{method} {words} {status} {' '.join(states)}")
        interaction_id, n = base, 2
        while interaction_id in used:
            interaction_id, n = f"{base}-{n}", n + 1
        used.add(interaction_id)
        interactions.append(_build_interaction(key, groups[key], interaction_id, path_override))
    metadata = {"recording_warnings": warnings} if warnings else {}
    return Contract(consumer=consumer, provider=provider, interactions=interactions, metadata=metadata)
