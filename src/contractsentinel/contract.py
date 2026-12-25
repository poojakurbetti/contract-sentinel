"""The contract model: what a consumer needs from a provider.

Contracts are plain YAML or JSON, so any language can write, read or record
them. A contract file looks like this::

    contractsentinel: 1
    consumer: web-shop
    provider: product-service
    interactions:
      - id: get-product
        description: fetch one product
        given:
          - state: product exists
            params: {id: 10}
        request:
          method: GET
          path: /products/10
          headers: {Accept: application/json}
        response:
          status: 200
          headers: {Content-Type: application/json}
          body:
            id: {$type: integer, $example: 10}
            name: {$type: string, $example: Desk lamp}
            discount: {$type: number, $optional: true, $nullable: true}
    messages:
      - id: price-changed
        description: price change event
        channel: product.price.changed
        payload:
          productId: {$type: integer, $example: 10}

See ``contractsentinel.matchers`` for the ``$`` matcher keys.
"""

from __future__ import annotations

import copy
import difflib
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import matchers
from .matchers import MISSING, example_of

FORMAT_VERSION = 1
HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})


class ContractError(ValueError):
    """The contract file is malformed."""


_TOP_KEYS = ("contractsentinel", "consumer", "provider", "metadata", "definitions", "interactions", "messages")
_INTERACTION_KEYS = ("id", "description", "given", "request", "response", "strict")
_REQUEST_KEYS = ("method", "path", "query", "headers", "body")
_RESPONSE_KEYS = ("status", "headers", "body")
_MESSAGE_KEYS = ("id", "description", "channel", "given", "payload", "metadata")


def _check_keys(obj: dict[str, Any], allowed: tuple[str, ...], where: str) -> None:
    """Reject typos such as ``methd`` instead of silently ignoring them."""
    for key in obj:
        if key not in allowed:
            hint = difflib.get_close_matches(str(key), allowed, n=1)
            suggestion = f" (did you mean '{hint[0]}'?)" if hint else f" (allowed: {', '.join(allowed)})"
            raise ContractError(f"{where}: unknown key '{key}'{suggestion}")


def _has_example(spec: Any) -> bool:
    """False for an optional parameter that has nothing to send (no $example)."""
    return not (matchers.is_optional(spec) and "$example" not in spec and "$equals" not in spec)


def _mapping(value: Any, where: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ContractError(f"{where} must be a mapping, got {type(value).__name__}")
    return dict(value)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "interaction"


@dataclass
class ProviderState:
    name: str
    params: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def parse(cls, raw: Any) -> ProviderState:
        if isinstance(raw, str):
            return cls(raw)
        if isinstance(raw, dict) and "state" in raw:
            return cls(str(raw["state"]), _mapping(raw.get("params"), f"params of provider state {raw['state']!r}"))
        raise ContractError(f"provider state must be a string or {{state, params}}, got {raw!r}")

    def to_dict(self) -> Any:
        return {"state": self.name, "params": self.params} if self.params else self.name


@dataclass
class HttpRequest:
    method: str
    path: Any  # literal path string or a matcher such as {$regex, $example}
    query: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, Any] = field(default_factory=dict)
    body: Any = MISSING  # MISSING = no expectation about the body

    @property
    def example_path(self) -> str:
        return str(example_of(self.path))

    def example_query(self) -> dict[str, Any]:
        return {k: example_of(v) for k, v in self.query.items() if _has_example(v)}

    def example_headers(self) -> dict[str, str]:
        return {k: str(example_of(v)) for k, v in self.headers.items() if _has_example(v)}

    def example_body(self) -> Any:
        return MISSING if self.body is MISSING else example_of(self.body)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"method": self.method, "path": self.path}
        if self.query:
            data["query"] = self.query
        if self.headers:
            data["headers"] = self.headers
        if self.body is not MISSING:
            data["body"] = self.body
        return data


@dataclass
class HttpResponse:
    status: int
    headers: dict[str, Any] = field(default_factory=dict)
    body: Any = MISSING

    def example_headers(self) -> dict[str, str]:
        return {k: str(example_of(v)) for k, v in self.headers.items() if _has_example(v)}

    def example_body(self) -> Any:
        return MISSING if self.body is MISSING else example_of(self.body)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"status": self.status}
        if self.headers:
            data["headers"] = self.headers
        if self.body is not MISSING:
            data["body"] = self.body
        return data


@dataclass
class Interaction:
    id: str
    description: str
    request: HttpRequest
    response: HttpResponse
    given: list[ProviderState] = field(default_factory=list)
    strict: bool | None = None  # None = use the verifier's default

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"id": self.id, "description": self.description}
        if self.given:
            data["given"] = [s.to_dict() for s in self.given]
        data["request"] = self.request.to_dict()
        data["response"] = self.response.to_dict()
        if self.strict is not None:
            data["strict"] = self.strict
        return data


@dataclass
class MessageInteraction:
    id: str
    description: str
    payload: Any
    channel: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    given: list[ProviderState] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"id": self.id, "description": self.description}
        if self.channel:
            data["channel"] = self.channel
        if self.given:
            data["given"] = [s.to_dict() for s in self.given]
        data["payload"] = self.payload
        if self.metadata:
            data["metadata"] = self.metadata
        return data


@dataclass
class Contract:
    consumer: str
    provider: str
    interactions: list[Interaction] = field(default_factory=list)
    messages: list[MessageInteraction] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    # -- construction ------------------------------------------------------

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        *,
        base_dir: str | Path | None = None,
        source: str | Path | None = None,
        ref_root: str | Path | None = None,
    ) -> Contract:
        """Build a contract from parsed YAML/JSON.

        ``$ref`` references are inlined first (see :mod:`contractsentinel.refs`): ``source`` is
        the file the data came from, ``base_dir`` the folder for relative paths when there is
        no file, and ``ref_root`` (optional) confines referenced files to one folder.
        """
        if not isinstance(data, dict):
            raise ContractError("a contract must be a mapping at the top level")
        _check_keys(data, _TOP_KEYS, "contract")
        data = _bundle(data, base_dir=base_dir, source=source, ref_root=ref_root)
        for key in ("consumer", "provider"):
            if not data.get(key) or not isinstance(data[key], str):
                raise ContractError(f"contract needs a '{key}' name")
        version = data.get("contractsentinel", FORMAT_VERSION)
        if version != FORMAT_VERSION:
            raise ContractError(f"unsupported contract format version {version!r} (expected {FORMAT_VERSION})")
        for key in ("interactions", "messages"):
            if data.get(key) is not None and not isinstance(data[key], list):
                raise ContractError(f"'{key}' must be a list")
        interactions = [_parse_interaction(raw, i) for i, raw in enumerate(data.get("interactions") or [])]
        messages = [_parse_message(raw, i) for i, raw in enumerate(data.get("messages") or [])]
        contract = cls(
            consumer=data["consumer"],
            provider=data["provider"],
            interactions=interactions,
            messages=messages,
            metadata=_mapping(data.get("metadata"), "metadata"),
        )
        seen: set[str] = set()
        for item in [*contract.interactions, *contract.messages]:
            if item.id in seen:
                raise ContractError(f"duplicate interaction id {item.id!r}")
            seen.add(item.id)
        return contract

    @classmethod
    def loads(cls, text: str, *, base_dir: str | Path | None = None, ref_root: str | Path | None = None) -> Contract:
        return cls.from_dict(_parse_document(text), base_dir=base_dir, ref_root=ref_root)

    @classmethod
    def load(cls, path: str | Path, *, ref_root: str | Path | None = None) -> Contract:
        path = Path(path)
        return cls.from_dict(_parse_document(path.read_text(encoding="utf-8")), source=path, ref_root=ref_root)

    # -- serialisation -----------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "contractsentinel": FORMAT_VERSION,
            "consumer": self.consumer,
            "provider": self.provider,
        }
        if self.metadata:
            data["metadata"] = self.metadata
        if self.interactions:
            data["interactions"] = [i.to_dict() for i in self.interactions]
        if self.messages:
            data["messages"] = [m.to_dict() for m in self.messages]
        return copy.deepcopy(data)

    def to_yaml(self) -> str:
        return yaml.safe_dump(self.to_dict(), sort_keys=False, allow_unicode=True, width=100)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)

    def dump(self, path: str | Path) -> None:
        path = Path(path)
        text = self.to_json() if path.suffix == ".json" else self.to_yaml()
        path.write_text(text, encoding="utf-8")

    def content_hash(self) -> str:
        """Stable hash of what the contract asks for (metadata excluded).

        Two publications with the same hash need no new provider verification.
        """
        data = self.to_dict()
        data.pop("metadata", None)
        canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(canonical.encode()).hexdigest()

    # -- queries -----------------------------------------------------------

    def interaction(self, interaction_id: str) -> Interaction:
        for item in self.interactions:
            if item.id == interaction_id:
                return item
        raise KeyError(interaction_id)

    def message(self, message_id: str) -> MessageInteraction:
        for item in self.messages:
            if item.id == message_id:
                return item
        raise KeyError(message_id)

    @property
    def provider_states(self) -> list[str]:
        names: list[str] = []
        for item in [*self.interactions, *self.messages]:
            for state in item.given:
                if state.name not in names:
                    names.append(state.name)
        return names

    def lint(self) -> list[str]:
        """Problems that would make the contract unreliable. Empty list = clean."""
        problems: list[str] = []
        if not self.interactions and not self.messages:
            problems.append("contract has no interactions or messages")
        for item in self.interactions:
            where = f"interaction {item.id!r}"
            req, res = item.request, item.response
            if req.method not in HTTP_METHODS:
                problems.append(f"{where}: unknown HTTP method {req.method!r}")
            path_example = example_of(req.path)
            if not isinstance(path_example, str) or not path_example.startswith("/"):
                problems.append(f"{where}: request path must start with '/' (got {path_example!r})")
            if matchers.is_matcher(req.path):
                problems += [f"{where}: request.path: {p}" for p in matchers.lint(req.path, "$.path")]
                if "$example" not in req.path and "$equals" not in req.path:
                    problems.append(f"{where}: request.path matcher needs an $example")
            problems += [f"{where}: request.query: {p}" for p in matchers.lint(req.query, "$.query")]
            problems += [f"{where}: request.headers: {p}" for p in matchers.lint(req.headers, "$.headers")]
            if req.body is not MISSING:
                problems += [f"{where}: request.body: {p}" for p in matchers.lint(req.body, "$.body")]
            if not (100 <= res.status <= 599):
                problems.append(f"{where}: response status {res.status} is not a valid HTTP status")
            problems += [f"{where}: response.headers: {p}" for p in matchers.lint(res.headers, "$.headers")]
            if res.body is not MISSING:
                problems += [f"{where}: response.body: {p}" for p in matchers.lint(res.body, "$.body")]
        for item in self.messages:
            where = f"message {item.id!r}"
            problems += [f"{where}: payload: {p}" for p in matchers.lint(item.payload, "$.payload")]
            problems += [f"{where}: metadata: {p}" for p in matchers.lint(item.metadata, "$.metadata")]
        return problems


def _parse_states(raw: Any) -> list[ProviderState]:
    if raw is None:
        return []
    if isinstance(raw, (str, dict)):
        raw = [raw]
    if not isinstance(raw, list):
        raise ContractError(f"'given' must be a state name, a {{state, params}} mapping or a list, got {type(raw).__name__}")
    return [ProviderState.parse(item) for item in raw]


def _parse_interaction(raw: Any, index: int) -> Interaction:
    if not isinstance(raw, dict):
        raise ContractError(f"interactions[{index}] must be a mapping")
    description = str(raw.get("description") or raw.get("id") or f"interaction {index + 1}")
    interaction_id = str(raw.get("id") or _slug(description))
    where = f"interaction {interaction_id!r}"
    _check_keys(raw, _INTERACTION_KEYS, where)
    req = raw.get("request")
    res = raw.get("response")
    if not isinstance(req, dict) or "path" not in req:
        raise ContractError(f"{where}: request needs at least a path")
    if not isinstance(res, dict) or "status" not in res:
        raise ContractError(f"{where}: response needs a status")
    _check_keys(req, _REQUEST_KEYS, f"{where} request")
    _check_keys(res, _RESPONSE_KEYS, f"{where} response")
    try:
        status = int(res["status"])
    except (TypeError, ValueError) as exc:
        raise ContractError(f"interaction {interaction_id!r}: response status must be a number") from exc
    request = HttpRequest(
        method=str(req.get("method", "GET")).upper(),
        path=req["path"],
        query=_mapping(req.get("query"), f"{where} request.query"),
        headers=_mapping(req.get("headers"), f"{where} request.headers"),
        body=req.get("body", MISSING),
    )
    response = HttpResponse(
        status=status,
        headers=_mapping(res.get("headers"), f"{where} response.headers"),
        body=res.get("body", MISSING),
    )
    strict = raw.get("strict")
    return Interaction(
        id=interaction_id,
        description=description,
        request=request,
        response=response,
        given=_parse_states(raw.get("given")),
        strict=None if strict is None else bool(strict),
    )


def _parse_message(raw: Any, index: int) -> MessageInteraction:
    if not isinstance(raw, dict):
        raise ContractError(f"messages[{index}] must be a mapping")
    description = str(raw.get("description") or raw.get("id") or f"message {index + 1}")
    message_id = str(raw.get("id") or _slug(description))
    _check_keys(raw, _MESSAGE_KEYS, f"message {message_id!r}")
    if "payload" not in raw:
        raise ContractError(f"message {message_id!r}: needs a payload spec")
    return MessageInteraction(
        id=message_id,
        description=description,
        payload=raw["payload"],
        channel=str(raw.get("channel") or ""),
        metadata=_mapping(raw.get("metadata"), f"message {message_id!r} metadata"),
        given=_parse_states(raw.get("given")),
    )


def _bundle(
    data: dict[str, Any],
    *,
    base_dir: str | Path | None,
    source: str | Path | None,
    ref_root: str | Path | None,
) -> dict[str, Any]:
    """Inline every ``$ref`` and drop ``definitions``; errors become ContractError."""
    from .refs import RefError, has_refs, resolve_refs

    if not has_refs(data):
        return {k: v for k, v in data.items() if k != "definitions"}
    try:
        bundled = resolve_refs(data, base_dir=base_dir, source=source, ref_root=ref_root, parse=_parse_document)
    except RefError as exc:
        raise ContractError(str(exc)) from exc
    except ContractError as exc:
        raise ContractError(f"in a $ref target: {exc}") from exc
    if not isinstance(bundled, dict):
        raise ContractError("a contract must be a mapping at the top level")
    _check_keys(bundled, _TOP_KEYS, "contract")
    return bundled


def is_contract_document(data: Any) -> bool:
    """True for a contract; False for a shared fragment (a file other contracts only ``$ref``)."""
    return isinstance(data, dict) and any(k in data for k in ("consumer", "provider", "interactions", "messages"))


def is_contract_file(path: str | Path) -> bool:
    """``is_contract_document`` for a file. Unreadable or unparseable files count as contracts,
    so that ``lint`` reports them instead of silently skipping them."""
    try:
        return is_contract_document(_parse_document(Path(path).read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, ContractError):
        return True


class _ContractLoader(yaml.SafeLoader):
    """YAML without timestamps: an unquoted ``2026-01-15`` stays text, because that is what JSON sends."""


_ContractLoader.yaml_implicit_resolvers = {
    first: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def _parse_document(text: str) -> Any:
    """Parse YAML or JSON. JSON is tried first, so tab-indented JSON works (YAML forbids tabs)."""
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
    try:
        return yaml.load(text, Loader=_ContractLoader)  # a SafeLoader
    except yaml.YAMLError as exc:
        raise ContractError(f"not valid YAML/JSON: {exc}") from exc


def lint_text(
    text: str,
    *,
    base_dir: str | Path | None = None,
    source: str | Path | None = None,
    ref_root: str | Path | None = None,
) -> list[str]:
    """Every problem with a contract document: YAML syntax, ``$ref`` targets, JSON Schema structure,
    then semantics.

    This is what ``contractsentinel lint`` and the MCP ``lint_contract`` tool report. Empty list = clean.
    """
    from .schema import schema_errors

    try:
        data = _parse_document(text)
    except ContractError as exc:
        return [str(exc)]
    problems = [f"schema: {p}" for p in schema_errors(data)]
    try:
        if not isinstance(data, dict):
            raise ContractError("a contract must be a mapping at the top level")
        _check_keys(data, _TOP_KEYS, "contract")
        bundled = _bundle(data, base_dir=base_dir, source=source, ref_root=ref_root)
        if bundled is not data and not problems:
            problems = [f"schema (after resolving $ref): {p}" for p in schema_errors(bundled)]
        contract = Contract.from_dict(bundled)
    except ContractError as exc:
        return [str(exc), *problems]
    return problems + contract.lint()


def lint_file(path: str | Path, *, ref_root: str | Path | None = None) -> list[str]:
    """``lint_text`` for a file on disk (relative ``$ref`` paths start from the file's folder)."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        return [f"cannot read {path}: {exc.strerror or exc}"]
    except UnicodeDecodeError as exc:
        return [f"{path} is not a text file ({exc.reason})"]
    return lint_text(text, source=path, ref_root=ref_root)


def load_contracts(path: str | Path) -> list[Contract]:
    """Load one contract file, or every *.yaml / *.yml / *.json contract in a directory.

    In a directory, shared fragments (files that only hold ``definitions`` for ``$ref``)
    are skipped.
    """
    path = Path(path)
    if path.is_dir():
        files = sorted(p for p in path.iterdir() if p.suffix in (".yaml", ".yml", ".json") and is_contract_file(p))
        return [Contract.load(p) for p in files]
    return [Contract.load(path)]
