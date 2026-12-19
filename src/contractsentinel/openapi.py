"""OpenAPI 3.0 / 3.1 support.

* :func:`load_spec` and :class:`OpenAPI` load a document and resolve ``$ref`` (cycle safe).
* :meth:`OpenAPI.json_schema` turns an OAS schema into JSON Schema 2020-12 (``nullable``,
  boolean ``exclusiveMinimum``/``exclusiveMaximum``, ``example``), with every referenced
  schema collected under ``$defs`` so recursive schemas stay finite.
* :func:`check_compatibility` checks a contract against a provider's OpenAPI in both
  directions: what the consumer *sends* must be accepted, and what the provider *returns*
  must be readable by the consumer. ``allOf`` is merged, and ``oneOf``/``anyOf`` with a
  ``discriminator`` pick the variant using ``mapping`` or the implicit schema name.
* :func:`drift_check` calls the running provider and reports where it no longer matches
  its own OpenAPI document.
* :func:`contract_from_openapi` / :func:`schema_to_spec` generate a starter contract.
"""

from __future__ import annotations

import copy
import datetime as _dt
import functools
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlparse

import httpx
import jsonschema
import yaml

from .contract import Contract, HttpRequest, HttpResponse, Interaction
from .matchers import (
    FORMATS,
    MISSING,
    check_format,
    child_path,
    example_of,
    inferred_type,
    is_matcher,
    is_optional,
    json_type,
    walk_fields,
)
from .matchers import match as match_spec
from .reports import JUnitCase, junit_xml

__all__ = [
    "CompatibilityReport",
    "DriftFinding",
    "DriftReport",
    "Finding",
    "OpenAPI",
    "OpenAPIError",
    "Operation",
    "check_compatibility",
    "contract_from_openapi",
    "drift_check",
    "load_spec",
    "path_matches_template",
    "schema_to_spec",
]

DRAFT_2020_12 = "https://json-schema.org/draft/2020-12/schema"
_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
_SCHEMA_DICT_KEYS = ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas")
_SCHEMA_LIST_KEYS = ("allOf", "anyOf", "oneOf", "prefixItems")
_SCHEMA_KEYS = (
    "additionalProperties",
    "not",
    "if",
    "then",
    "else",
    "contains",
    "propertyNames",
    "unevaluatedItems",
    "unevaluatedProperties",
    "additionalItems",
    "contentSchema",
)
_UUID_EXAMPLE = "3fa85f64-5717-4562-b3fc-2c963f66afa6"


class OpenAPIError(ValueError):
    """The OpenAPI document is missing, malformed, not OpenAPI 3.x, or uses an unsupported reference."""


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def load_spec(
    source: str | Path | dict[str, Any] | OpenAPI, *, ref_root: str | Path | None = None
) -> dict[str, Any]:
    """Load an OpenAPI 3.x document from a file path, YAML/JSON text or a dict.

    A spec split across files (``$ref: schemas/product.yaml`` or
    ``common.yaml#/components/schemas/Money``) is bundled into one document when it is
    loaded from a file; ``ref_root`` optionally confines those files to one folder.

    Raises :class:`OpenAPIError` when the input is not an OpenAPI 3.0/3.1 document
    (Swagger 2.0 included), so callers get one clear error instead of a crash later.
    """
    if isinstance(source, OpenAPI):
        return source.spec
    origin: Path | None = None
    if isinstance(source, dict):
        data: Any = _jsonify(source)
    elif isinstance(source, Path):
        origin = source
        data = _parse_text(_read_file(source))
    elif isinstance(source, str):
        origin = _as_file(source)
        data = _parse_text(_read_file(origin) if origin else _text_or_file(source))
    else:
        raise OpenAPIError(f"cannot load an OpenAPI document from a {type(source).__name__}")
    if isinstance(data, dict) and _has_external_refs(data):
        data = bundle_external_refs(data, origin, ref_root=ref_root)
    if not isinstance(data, dict):
        raise OpenAPIError("an OpenAPI document must be a mapping at the top level")
    version = data.get("openapi")
    if version is None:
        if "swagger" in data:
            raise OpenAPIError(
                f"this is a Swagger {data['swagger']} document; ContractSentinel needs OpenAPI 3.0 or 3.1 "
                "(convert it first, for example with swagger2openapi)"
            )
        raise OpenAPIError("not an OpenAPI document: the top-level 'openapi' field is missing")
    if not str(version).startswith("3."):
        raise OpenAPIError(f"unsupported OpenAPI version {version!r} (expected 3.0.x or 3.1.x)")
    paths = data.get("paths")
    if paths is not None and not isinstance(paths, dict):
        raise OpenAPIError("'paths' must be a mapping of path templates to path items")
    return data


BUNDLE_KEY = "x-contractsentinel-bundled"


def _as_file(source: str) -> Path | None:
    stripped = source.strip()
    if "\n" in stripped or stripped.startswith("{") or len(stripped) >= 4096:
        return None
    candidate = Path(stripped).expanduser()
    try:
        return candidate if candidate.is_file() else None
    except OSError:
        return None


def _has_external_refs(node: Any) -> bool:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and not ref.startswith("#"):
            return True
        return any(_has_external_refs(v) for v in node.values())
    if isinstance(node, list):
        return any(_has_external_refs(v) for v in node)
    return False


def bundle_external_refs(
    spec: dict[str, Any], origin: str | Path | None, *, ref_root: str | Path | None = None
) -> dict[str, Any]:
    """Inline references to other local files so the document is self-contained.

    Each referenced target (file + JSON pointer) is copied once under
    ``x-contractsentinel-bundled`` and every ``$ref`` to it is rewritten to a local pointer,
    so recursive schemas that span files keep working. Remote URLs are refused.
    """
    if origin is None:
        raise OpenAPIError(
            "this OpenAPI document references other files ($ref: 'other.yaml...'); "
            "load it from its file path so the references can be found"
        )
    root_file = Path(origin).resolve()
    limit = Path(ref_root).resolve() if ref_root else None
    documents: dict[Path, Any] = {root_file: spec}
    bundled: dict[str, Any] = {}
    keys: dict[tuple[Path, str], str] = {}

    def document(path: Path) -> Any:
        if path not in documents:
            if limit is not None and not path.is_relative_to(limit):
                raise OpenAPIError(f"$ref to {path} is outside the allowed folder {limit}")
            documents[path] = _parse_text(_read_file(path))
        return documents[path]

    def target_key(path: Path, fragment: str) -> str:
        if (path, fragment) in keys:
            return keys[(path, fragment)]
        stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{path.stem}{fragment.replace('/', '_')}").strip("_") or "ref"
        key, n = stem, 2
        while key in bundled:
            key, n = f"{stem}_{n}", n + 1
        keys[(path, fragment)] = key
        bundled[key] = None  # reserve the name first: breaks cycles between files
        node = document(path)
        for token in _pointer_tokens("#" + fragment) if fragment else []:
            if isinstance(node, dict) and token in node:
                node = node[token]
            elif isinstance(node, list) and token.isdigit() and int(token) < len(node):
                node = node[int(token)]
            else:
                raise OpenAPIError(f"$ref '{path.name}#{fragment}' points at nothing")
        bundled[key] = rewrite(copy.deepcopy(node), path)
        return key

    def rewrite(node: Any, current: Path) -> Any:
        if isinstance(node, list):
            return [rewrite(item, current) for item in node]
        if not isinstance(node, dict):
            return node
        out = {k: rewrite(v, current) for k, v in node.items() if k != "$ref"}
        ref = node.get("$ref")
        if isinstance(ref, str):
            if "://" in ref:
                raise OpenAPIError(f"remote $ref {ref!r} is not supported; download it next to the spec")
            file_part, _, fragment = ref.partition("#")
            target = (current.parent / unquote(file_part)).resolve() if file_part else current
            if target == root_file:
                out["$ref"] = "#" + fragment  # points back into the main document
            else:
                out["$ref"] = f"#/{BUNDLE_KEY}/{target_key(target, fragment)}"
        elif "$ref" in node:
            out["$ref"] = ref
        return out

    result = rewrite(copy.deepcopy(spec), root_file)
    if bundled:
        result[BUNDLE_KEY] = {**result.get(BUNDLE_KEY, {}), **bundled}
    return result


def _read_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise OpenAPIError(f"cannot read OpenAPI file {path}: {exc.strerror or exc}") from exc


def _text_or_file(source: str) -> str:
    stripped = source.strip()
    if "\n" not in stripped and not stripped.startswith("{") and len(stripped) < 4096:
        candidate = Path(stripped).expanduser()
        try:
            if candidate.is_file():
                return _read_file(candidate)
        except OSError:
            pass
        if not stripped.startswith(("openapi", "swagger")):
            raise OpenAPIError(f"OpenAPI file not found: {stripped}")
    return source


def _parse_text(text: str) -> Any:
    try:
        return _jsonify(yaml.safe_load(text))
    except yaml.YAMLError as exc:
        raise OpenAPIError(f"OpenAPI document is not valid YAML/JSON: {exc}") from exc


def _jsonify(value: Any) -> Any:
    """Make YAML output JSON-safe: keys become strings (``200:`` -> ``"200"``), dates become ISO text."""
    if isinstance(value, dict):
        return {str(k) if not isinstance(k, bool) else str(k).lower(): _jsonify(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonify(v) for v in value]
    if isinstance(value, (_dt.date, _dt.datetime)):
        return value.isoformat()
    return value


def _pointer_tokens(ref: str) -> list[str]:
    fragment = ref.split("#", 1)[1] if "#" in ref else ref
    return [t.replace("~1", "/").replace("~0", "~") for t in fragment.split("/") if t != ""]


def _escape_token(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _ref_name(ref: str) -> str:
    tokens = _pointer_tokens(ref)
    return tokens[-1] if tokens else ref


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=1024)
def _template_regex(template: str) -> tuple[re.Pattern[str], tuple[str, ...]]:
    names: list[str] = []
    pattern = ""
    position = 0
    for found in re.finditer(r"\{([^}/]+)\}", template):
        pattern += re.escape(template[position : found.start()]) + "([^/]+)"
        names.append(found.group(1))
        position = found.end()
    pattern += re.escape(template[position:])
    return re.compile(f"^{pattern}$"), tuple(names)


def path_matches_template(template: str, concrete_path: str) -> dict[str, str] | None:
    """Match a concrete path such as ``/products/10`` to ``/products/{id}``; returns the path parameters."""
    regex, names = _template_regex(template)
    found = regex.match(concrete_path)
    if found is None:
        return None
    return dict(zip(names, found.groups(), strict=False))


def _normalise_template(template: str) -> str:
    return re.sub(r"\{[^}/]+\}", "{}", template).rstrip("/") or "/"


# ---------------------------------------------------------------------------
# The document
# ---------------------------------------------------------------------------


@dataclass
class Operation:
    """One documented operation (method + path template)."""

    method: str
    path_template: str
    operation_id: str | None
    parameters: list[dict[str, Any]]
    request_body: dict[str, Any] | None
    responses: dict[str, Any]
    raw: dict[str, Any] = field(repr=False, default_factory=dict)

    @property
    def label(self) -> str:
        """``METHOD /path/template``, for messages."""
        return f"{self.method} {self.path_template}"

    def params(self, location: str) -> list[dict[str, Any]]:
        """The parameters of one location: ``path``, ``query``, ``header`` or ``cookie``."""
        return [p for p in self.parameters if p.get("in") == location]

    def match_path(self, concrete_path: str) -> dict[str, str] | None:
        """The path parameters if ``concrete_path`` matches this template, else None."""
        return path_matches_template(self.path_template, concrete_path)


class OpenAPI:
    """A loaded OpenAPI 3.x document, with helpers to find operations and their schemas."""

    def __init__(self, spec: dict[str, Any] | str | Path) -> None:
        self.spec = load_spec(spec)
        self._operations: list[Operation] | None = None
        self._converter: _Converter | None = None

    @classmethod
    def from_source(cls, source: OpenAPI | dict[str, Any] | str | Path) -> OpenAPI:
        """Return ``source`` if it is already an :class:`OpenAPI`, otherwise load it."""
        return source if isinstance(source, OpenAPI) else cls(source)

    @property
    def version(self) -> str:
        """The ``openapi`` version string, such as ``3.0.3``."""
        return str(self.spec.get("openapi"))

    @property
    def title(self) -> str:
        """``info.title``, or an empty string."""
        info = self.spec.get("info") if isinstance(self.spec.get("info"), dict) else {}
        return str(info.get("title") or "")

    # -- references ----------------------------------------------------------

    def resolve_ref(self, ref: str) -> Any:
        """Resolve a local JSON pointer such as ``#/components/schemas/Product``."""
        if not isinstance(ref, str) or not ref.startswith("#"):
            raise OpenAPIError(f"external $ref {ref!r} was not bundled; load the spec from its file path")
        node: Any = self.spec
        for token in _pointer_tokens(ref):
            if isinstance(node, dict) and token in node:
                node = node[token]
            elif isinstance(node, list) and token.isdigit() and int(token) < len(node):
                node = node[int(token)]
            else:
                raise OpenAPIError(f"$ref {ref!r} does not point at anything in the document")
        return node

    def deref(self, obj: Any) -> Any:
        """Follow ``$ref`` chains of a non-schema object (parameter, response, request body)."""
        seen: set[str] = set()
        while isinstance(obj, dict) and isinstance(obj.get("$ref"), str):
            ref = obj["$ref"]
            if ref in seen:
                raise OpenAPIError(f"circular $ref {ref!r}")
            seen.add(ref)
            obj = self.resolve_ref(ref)
        return obj

    # -- operations ----------------------------------------------------------

    def operations(self) -> list[Operation]:
        """Every operation in the document, with path-level parameters merged in."""
        if self._operations is None:
            ops: list[Operation] = []
            for template, raw_item in (self.spec.get("paths") or {}).items():
                item = self.deref(raw_item)
                if not isinstance(item, dict):
                    continue
                shared = [self.deref(p) for p in _as_list(item.get("parameters")) if isinstance(p, dict)]
                for method in _METHODS:
                    raw = item.get(method)
                    if not isinstance(raw, dict):
                        continue
                    own = [self.deref(p) for p in _as_list(raw.get("parameters")) if isinstance(p, dict)]
                    merged: dict[tuple[Any, Any], dict[str, Any]] = {}
                    for param in [*shared, *own]:
                        # a parameter needs a name and a location; anything else is unusable and skipped
                        if isinstance(param, dict) and isinstance(param.get("name"), str) and isinstance(param.get("in"), str):
                            merged[(param["name"], param["in"])] = param
                    body = self.deref(raw["requestBody"]) if isinstance(raw.get("requestBody"), dict) else None
                    responses_raw = raw.get("responses") if isinstance(raw.get("responses"), dict) else {}
                    responses = {str(code): self.deref(resp) for code, resp in responses_raw.items()}
                    ops.append(
                        Operation(
                            method=method.upper(),
                            path_template=str(template),
                            operation_id=raw["operationId"] if isinstance(raw.get("operationId"), str) else None,
                            parameters=list(merged.values()),
                            request_body=body if isinstance(body, dict) else None,
                            responses={k: v for k, v in responses.items() if isinstance(v, dict)},
                            raw=raw,
                        )
                    )
            self._operations = ops
        return list(self._operations)

    def _base_paths(self) -> list[str]:
        bases: list[str] = []
        for server in _as_list(self.spec.get("servers")):
            if isinstance(server, dict) and isinstance(server.get("url"), str) and "{" not in server["url"]:
                base = urlparse(server["url"]).path.rstrip("/")
                if base and base not in bases:
                    bases.append(base)
        return bases

    def find_operation(self, method: str, concrete_path: str) -> Operation | None:
        """Find the operation for ``method`` and a concrete path such as ``/products/10``.

        Literal templates win over parameterised ones (``/products/search`` before
        ``/products/{id}``). Server base paths (``servers[].url``) are tried as prefixes.
        """
        method = method.upper()
        path = concrete_path.split("?", 1)[0].split("#", 1)[0] or "/"
        variants = [path]
        if len(path) > 1 and path.endswith("/"):
            variants.append(path.rstrip("/"))
        for base in self._base_paths():
            for candidate in list(variants):
                if candidate.startswith(base + "/") or candidate == base:
                    variants.append(candidate[len(base) :] or "/")
        for candidate in variants:
            found = [op for op in self.operations() if op.method == method and op.match_path(candidate) is not None]
            if found:
                return min(found, key=lambda op: (op.path_template.count("{"), -len(op.path_template)))
        return None

    def operations_for_path(self, concrete_path: str) -> list[Operation]:
        """Operations of any method whose template matches the path (used for helpful errors)."""
        return [op for op in self.operations() if op.match_path(concrete_path.split("?", 1)[0]) is not None]

    # -- responses and bodies ------------------------------------------------

    def response_for(self, op: Operation, status: int) -> tuple[str, dict[str, Any]] | None:
        """The documented response for a status: exact code, then ``NXX``, then ``default``."""
        code = str(status)
        if code in op.responses:
            return code, op.responses[code]
        family = f"{int(status) // 100}XX"
        for key, response in op.responses.items():
            if key.upper() == family:
                return key, response
        if "default" in op.responses:
            return "default", op.responses["default"]
        return None

    def response_schema(self, op: Operation, status: int, content_type: str = "application/json") -> dict[str, Any] | None:
        """The raw OAS schema of a response body, or None when nothing is documented."""
        found = self.response_for(op, status)
        if found is None:
            return None
        media = _pick_media(found[1].get("content"), content_type)
        if media is None or not isinstance(media[1], dict):
            return None
        schema = media[1].get("schema")
        return schema if isinstance(schema, dict) else None

    def request_schema(self, op: Operation, content_type: str = "application/json") -> dict[str, Any] | None:
        """The raw OAS schema of the request body, or None when nothing is documented."""
        if not op.request_body:
            return None
        media = _pick_media(op.request_body.get("content"), content_type)
        if media is None or not isinstance(media[1], dict):
            return None
        schema = media[1].get("schema")
        return schema if isinstance(schema, dict) else None

    # -- schemas -------------------------------------------------------------

    def json_schema(self, schema: Any) -> dict[str, Any]:
        """Convert an OAS schema to a self-contained JSON Schema 2020-12 document.

        ``nullable`` becomes a ``"null"`` type, boolean ``exclusiveMinimum``/``exclusiveMaximum``
        become numbers, ``example`` becomes ``examples``, and every ``$ref`` points into ``$defs``.
        """
        return copy.deepcopy(self._document(self._convert(schema)))

    def _conv(self) -> _Converter:
        if self._converter is None:
            self._converter = _Converter(self)
        return self._converter

    def _convert(self, schema: Any) -> Any:
        return self._conv().convert(schema)

    def _document(self, converted: Any) -> dict[str, Any]:
        if converted is True or converted is None:
            converted = {}
        elif converted is False:
            converted = {"not": {}}
        doc = dict(converted)
        defs = self._reachable_defs(converted)
        if isinstance(doc.get("$defs"), dict):
            defs = {**doc["$defs"], **defs}
        if defs:
            doc["$defs"] = defs
        doc.setdefault("$schema", DRAFT_2020_12)
        return doc

    def _reachable_defs(self, schema: Any) -> dict[str, Any]:
        """Only the ``$defs`` entries a converted schema can reach (transitively)."""
        defs = self._conv().defs
        found: dict[str, Any] = {}
        stack = [schema]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                ref = node.get("$ref")
                if isinstance(ref, str) and ref.startswith("#/$defs/"):
                    key = ref[len("#/$defs/") :].replace("~1", "/").replace("~0", "~")
                    if key in defs and key not in found:
                        found[key] = defs[key]
                        stack.append(defs[key])
                stack.extend(v for k, v in node.items() if k != "$ref")
            elif isinstance(node, list):
                stack.extend(node)
        return found

    def _resolver(self) -> _Resolver:
        return _Resolver(self)


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _media_base(media_type: str) -> str:
    return media_type.split(";", 1)[0].strip().lower()


def _is_json_media(media_type: str) -> bool:
    base = _media_base(media_type)
    return base == "application/json" or base.endswith("+json") or base == "text/json"


def _pick_media(content: Any, content_type: str) -> tuple[str, Any] | None:
    """Choose the documented media type for a content type (exact, JSON family, wildcard)."""
    if not isinstance(content, dict) or not content:
        return None
    want = _media_base(content_type or "application/json")
    by_base = {_media_base(k): k for k in content}
    if want in by_base:
        return by_base[want], content[by_base[want]]
    if _is_json_media(want):
        for key in content:
            if _is_json_media(key):
                return key, content[key]
    major = want.split("/", 1)[0]
    for wildcard in (f"{major}/*", "*/*"):
        if wildcard in by_base:
            return by_base[wildcard], content[by_base[wildcard]]
    return None


# ---------------------------------------------------------------------------
# OAS -> JSON Schema 2020-12
# ---------------------------------------------------------------------------


class _Converter:
    """Converts OAS schemas to JSON Schema 2020-12, collecting referenced schemas in ``defs``."""

    def __init__(self, api: OpenAPI) -> None:
        self.api = api
        self.defs: dict[str, Any] = {}
        self.keys: dict[str, str] = {}  # original $ref -> $defs key

    def ref(self, ref: str) -> str:
        key = self.keys.get(ref)
        if key is None:
            key = self._new_key(ref)
            self.keys[ref] = key
            self.defs[key] = {}  # placeholder first: keeps recursive schemas finite
            self.defs[key] = self.convert(self.api.resolve_ref(ref))
        return "#/$defs/" + _escape_token(key)

    def _new_key(self, ref: str) -> str:
        tokens = _pointer_tokens(ref)
        is_component = len(tokens) == 3 and tokens[:2] == ["components", "schemas"]
        key = tokens[2] if is_component else ("_".join(tokens) or "root")
        base, number = key, 2
        while key in self.defs:
            key = f"{base}_{number}"
            number += 1
        return key

    def convert(self, schema: Any) -> Any:
        if isinstance(schema, bool):
            return schema
        if not isinstance(schema, dict):
            return {}  # a malformed schema (a string, a number, a list) constrains nothing we can trust
        if isinstance(schema.get("$ref"), str):
            ref = schema["$ref"]
            target = self.ref(ref) if ref.startswith("#") else ref
            siblings = {k: v for k, v in schema.items() if k != "$ref"}
            nullable = siblings.pop("nullable", None) is True
            out: dict[str, Any] = {"$ref": target}
            if siblings:
                out.update(self._keywords(siblings))
            if nullable:
                return {"anyOf": [out, {"type": "null"}]}
            return out
        return self._keywords(schema)

    def _keywords(self, schema: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in schema.items():
            if key == "nullable" or not _well_formed(key, value):
                continue  # malformed keyword values are dropped instead of trusted
            if key in ("exclusiveMinimum", "exclusiveMaximum") and isinstance(value, bool):
                continue
            if key == "example":
                if "examples" not in schema:
                    out["examples"] = [value]
                continue
            if key in _SCHEMA_DICT_KEYS and isinstance(value, dict):
                out[key] = {name: self.convert(sub) for name, sub in value.items()}
            elif key in _SCHEMA_LIST_KEYS and isinstance(value, list):
                out[key] = [self.convert(sub) for sub in value]
            elif key == "items":
                if isinstance(value, list):
                    out["prefixItems"] = [self.convert(sub) for sub in value]
                else:
                    out[key] = self.convert(value)
            elif key in _SCHEMA_KEYS:
                out[key] = self.convert(value)
            elif key == "discriminator":
                out[key] = self._discriminator(value)
            elif key == "required":
                out[key] = [r for r in value if isinstance(r, str)]
            elif key == "type":
                out[key] = value if isinstance(value, str) else [t for t in value if isinstance(t, str) and t in _JSON_TYPES]
            else:
                out[key] = value
        for flag, bound in (("exclusiveMinimum", "minimum"), ("exclusiveMaximum", "maximum")):
            if schema.get(flag) is True and bound in schema:
                out[flag] = schema[bound]
                out.pop(bound, None)
        if schema.get("nullable") is True:
            out = _add_null(out)
        return out

    def _discriminator(self, value: dict[str, Any]) -> dict[str, Any]:
        out = dict(value)
        mapping = value.get("mapping")
        if mapping is not None and not isinstance(mapping, dict):
            out.pop("mapping")
        if isinstance(mapping, dict):
            converted: dict[str, Any] = {}
            for name, target in mapping.items():
                if isinstance(target, str) and "/" not in target and "#" not in target:
                    target = f"#/components/schemas/{target}"
                if isinstance(target, str) and target.startswith("#"):
                    try:
                        converted[str(name)] = self.ref(target)
                    except OpenAPIError:
                        converted[str(name)] = target
                else:
                    converted[str(name)] = target
            out["mapping"] = converted
        return out


_JSON_TYPES = frozenset({"string", "integer", "number", "boolean", "object", "array", "null"})
_NUMBER_KEYS = frozenset({"minimum", "maximum", "multipleOf", "minLength", "maxLength", "minItems", "maxItems",
                          "minProperties", "maxProperties"})


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _well_formed(key: str, value: Any) -> bool:
    """Is this schema keyword's value of a usable shape? Malformed ones are dropped."""
    if key in _SCHEMA_DICT_KEYS:
        return isinstance(value, dict)
    if key in _SCHEMA_LIST_KEYS:
        return isinstance(value, list)
    if key in _SCHEMA_KEYS:
        return isinstance(value, (dict, bool))
    if key == "items":
        return isinstance(value, (dict, bool, list))
    if key == "type":
        if isinstance(value, str):
            return value in _JSON_TYPES
        return isinstance(value, list) and any(isinstance(t, str) and t in _JSON_TYPES for t in value)
    if key == "required":
        return isinstance(value, list)
    if key in ("enum", "examples"):
        return isinstance(value, list)
    if key == "discriminator":
        return isinstance(value, dict) and isinstance(value.get("propertyName"), str)
    if key in ("pattern", "format"):
        return isinstance(value, str)
    if key in _NUMBER_KEYS:
        return _is_number(value)
    if key in ("exclusiveMinimum", "exclusiveMaximum"):
        return isinstance(value, bool) or _is_number(value)
    if key in ("readOnly", "writeOnly", "deprecated", "uniqueItems"):
        return isinstance(value, bool)
    return True


def _add_null(schema: dict[str, Any]) -> dict[str, Any]:
    out = dict(schema)
    kind = out.get("type")
    if kind is not None and "const" not in out:
        kinds = [kind] if isinstance(kind, str) else list(kind)
        if "null" not in kinds:
            kinds.append("null")
        out["type"] = kinds
        if isinstance(out.get("enum"), list) and None not in out["enum"]:
            out["enum"] = [*out["enum"], None]
        return out
    return {"anyOf": [out, {"type": "null"}]}


# ---------------------------------------------------------------------------
# Schema resolution for analysis (works on converted schemas)
# ---------------------------------------------------------------------------


def _type_set(value: Any) -> set[str]:
    if isinstance(value, str):
        return {value}
    if isinstance(value, list):
        return {v for v in value if isinstance(v, str)}
    return set()


def _intersect_types(first: Any, second: Any) -> Any:
    a, b = _type_set(first), _type_set(second)
    out = a & b
    if "integer" in a and "number" in b:
        out.add("integer")
    if "number" in a and "integer" in b:
        out.add("integer")
    ordered = sorted(out)
    return ordered[0] if len(ordered) == 1 else ordered


def _merge_schemas(first: dict[str, Any], second: dict[str, Any]) -> dict[str, Any]:
    """Merge two resolved schemas the way ``allOf`` combines them."""
    out = dict(first)
    for key, value in second.items():
        if key not in out:
            out[key] = value
            continue
        mine = out[key]
        if key == "properties" and isinstance(mine, dict) and isinstance(value, dict):
            props = dict(mine)
            for name, sub in value.items():
                props[name] = {"allOf": [props[name], sub]} if name in props else sub
            out[key] = props
        elif key == "required" and isinstance(mine, list) and isinstance(value, list):
            out[key] = list(dict.fromkeys([*mine, *value]))
        elif key == "type":
            out[key] = _intersect_types(mine, value)
        elif key == "enum" and isinstance(mine, list) and isinstance(value, list):
            out[key] = [v for v in mine if v in value]
        elif key in ("additionalProperties", "unevaluatedProperties"):
            out[key] = False if (mine is False or value is False) else mine
        elif key in ("minimum", "minLength", "minItems", "exclusiveMinimum"):
            out[key] = max(mine, value) if _both_numbers(mine, value) else mine
        elif key in ("maximum", "maxLength", "maxItems", "exclusiveMaximum"):
            out[key] = min(mine, value) if _both_numbers(mine, value) else mine
        elif key == "items" and mine != value:
            out[key] = {"allOf": [mine, value]}
    return out


def _both_numbers(a: Any, b: Any) -> bool:
    return all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (a, b))


def _types(schema: dict[str, Any]) -> set[str] | None:
    """The JSON types a resolved schema allows, or None when it does not say."""
    if "type" in schema:
        return _type_set(schema["type"]) or None
    if "const" in schema:
        return {json_type(schema["const"])}
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        return {json_type(v) for v in schema["enum"]}
    if any(k in schema for k in ("properties", "additionalProperties", "patternProperties", "required")):
        return {"object"}
    if any(k in schema for k in ("items", "prefixItems")):
        return {"array"}
    return None


def _accepts(reader: str, value_type: str) -> bool:
    """Can something expecting ``reader`` handle a value of ``value_type``?"""
    return reader == "any" or reader == value_type or (reader == "number" and value_type == "integer")


def _closed(schema: dict[str, Any]) -> bool:
    return schema.get("additionalProperties") is False or schema.get("unevaluatedProperties") is False


def _fmt_types(types: set[str] | None) -> str:
    return " or ".join(sorted(types)) if types else "any type"


class _Resolver:
    """Follows ``$ref`` into the converter's ``$defs`` and merges ``allOf``."""

    def __init__(self, api: OpenAPI) -> None:
        self.api = api
        self.conv = api._conv()

    def target(self, ref: str) -> Any:
        if ref.startswith("#/$defs/"):
            return self.conv.defs.get(ref[len("#/$defs/") :].replace("~1", "/").replace("~0", "~"), {})
        return {}

    def deref(self, schema: Any) -> dict[str, Any]:
        seen: set[str] = set()
        extra: dict[str, Any] = {}
        while isinstance(schema, dict) and isinstance(schema.get("$ref"), str):
            ref = schema["$ref"]
            if ref in seen:
                return {}
            seen.add(ref)
            for key, value in schema.items():
                if key not in ("$ref", "$defs", "$schema"):
                    extra.setdefault(key, value)
            schema = self.target(ref)
        if schema is False:
            schema = {"not": {}}
        if not isinstance(schema, dict):
            schema = {}
        if extra:
            schema = {**schema, **extra}
        return {k: v for k, v in schema.items() if k not in ("$defs", "$schema")}

    def resolve(self, schema: Any, depth: int = 0) -> dict[str, Any]:
        resolved = self.deref(schema)
        if isinstance(resolved.get("allOf"), list) and depth < 16:
            merged = {k: v for k, v in resolved.items() if k != "allOf"}
            for part in resolved["allOf"]:
                merged = _merge_schemas(merged, self.resolve(part, depth + 1))
            resolved = merged
        return resolved

    def is_null_only(self, schema: Any) -> bool:
        resolved = self.resolve(schema)
        return _types(resolved) == {"null"}

    def split_null(self, schema: dict[str, Any], depth: int = 0) -> tuple[dict[str, Any], bool]:
        """Separate "may be null" from the rest of a resolved schema."""
        nullable = "null" in _type_set(schema.get("type")) or (
            isinstance(schema.get("enum"), list) and None in schema["enum"]
        )
        for key in ("anyOf", "oneOf"):
            variants = schema.get(key)
            if not isinstance(variants, list):
                continue
            rest = [v for v in variants if not self.is_null_only(v)]
            if len(rest) == len(variants) or not rest:
                continue
            nullable = True
            others = {k: v for k, v in schema.items() if k != key}
            if len(rest) == 1 and depth < 8:
                inner = self.resolve(rest[0])
                merged = _merge_schemas(others, inner) if others else inner
                return self.split_null(merged, depth + 1)[0], True
            schema = {**others, key: rest}
        return schema, nullable

    def validator(self, schema: Any, *, ignore_required: bool = False) -> jsonschema.Draft202012Validator:
        document = _with_discriminators(self.api._document(schema))
        document = _without_required(document) if ignore_required else _without_read_only_required(document)
        return jsonschema.Draft202012Validator(document, format_checker=_FORMAT_CHECKER)


def _without_read_only_required(document: dict[str, Any]) -> dict[str, Any]:
    """Requests: OpenAPI says ``required`` does not apply to ``readOnly`` properties."""
    defs = document.get("$defs") if isinstance(document.get("$defs"), dict) else {}

    def read_only(prop: Any, depth: int = 0) -> bool:
        if not isinstance(prop, dict) or depth > 8:
            return False
        if prop.get("readOnly") is True:
            return True
        ref = prop.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            return read_only(defs.get(ref[len("#/$defs/") :].replace("~1", "/").replace("~0", "~")), depth + 1)
        return False

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(n) for n in node]
        if not isinstance(node, dict):
            return node
        out = {k: walk(v) if k not in ("enum", "const", "examples", "default") else v for k, v in node.items()}
        props = node.get("properties")
        if isinstance(out.get("required"), list) and isinstance(props, dict):
            out["required"] = [r for r in out["required"] if not read_only(props.get(r))]
        return out

    return walk(document)


def _with_discriminators(schema: Any) -> Any:
    """Make ``oneOf``/``anyOf`` + ``discriminator`` validate the way OpenAPI means it.

    Plain JSON Schema ``oneOf`` fails when variants overlap ("valid under each of ..."), which is
    common with a discriminator. Here the discriminator value selects the variant (``mapping`` or
    the implicit schema name) through ``if``/``then``, and ``oneOf`` becomes ``anyOf``.
    """
    if isinstance(schema, list):
        return [_with_discriminators(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    out = {k: _with_discriminators(v) if k not in ("enum", "const", "examples", "default") else v
           for k, v in schema.items()}
    disc = schema.get("discriminator")
    keyword = "oneOf" if isinstance(out.get("oneOf"), list) else "anyOf" if isinstance(out.get("anyOf"), list) else None
    if not (keyword and isinstance(disc, dict) and isinstance(disc.get("propertyName"), str)):
        return out
    prop = disc["propertyName"]
    variants = out.pop(keyword)
    targets: dict[str, Any] = {}
    mapping = disc.get("mapping") if isinstance(disc.get("mapping"), dict) else {}
    for value, target in mapping.items():
        if isinstance(target, str):
            targets[str(value)] = {"$ref": target}
    named = [v for v in variants if isinstance(v, dict) and isinstance(v.get("$ref"), str)]
    for variant in named:
        targets.setdefault(_ref_name(variant["$ref"]), variant)
    rules = [
        {"if": {"properties": {prop: {"const": value}}, "required": [prop]}, "then": target}
        for value, target in targets.items()
    ]
    out["anyOf"] = variants
    if len(named) == len(variants) and targets:
        rules.append({"properties": {prop: {"enum": list(targets)}}})
    out["allOf"] = [*out.get("allOf", []), *rules]
    return out


def _without_required(schema: Any) -> Any:
    """A copy of a schema with ``required`` removed at every level (types, enums, formats, bounds stay)."""
    if isinstance(schema, list):
        return [_without_required(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key in ("required", "dependentRequired"):
            continue
        if key in _SCHEMA_DICT_KEYS and isinstance(value, dict):
            out[key] = {name: _without_required(sub) for name, sub in value.items()}
        elif key in ("enum", "const", "examples", "default", "discriminator"):
            out[key] = value
        else:
            out[key] = _without_required(value)
    return out


def _format_check(fmt: str) -> Any:
    return lambda value: not isinstance(value, str) or check_format(fmt, value)


def _make_format_checker() -> jsonschema.FormatChecker:
    checker = jsonschema.FormatChecker()
    for fmt in FORMATS:
        checker.checks(fmt)(_format_check(fmt))
    return checker


_FORMAT_CHECKER = _make_format_checker()


def _error_path(base: str, error: jsonschema.ValidationError) -> str:
    path = base
    for part in error.absolute_path:
        path = child_path(path, part)
    if error.validator == "required":
        found = re.match(r"^(['\"])(.*)\1 is a required property", error.message)
        if found:
            path = child_path(path, found.group(2))
    return path


def _short(text: str, limit: int = 220) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _validation_problems(
    resolver: _Resolver, schema: Any, instance: Any, base: str, *, ignore_required: bool = False
) -> list[tuple[str, str]]:
    try:
        validator = resolver.validator(schema, ignore_required=ignore_required)
        errors = sorted(validator.iter_errors(instance), key=lambda e: list(map(str, e.absolute_path)))
    except (jsonschema.SchemaError, jsonschema.exceptions.UnknownType) as exc:
        return [(base, f"the provider schema itself is invalid: {_short(str(exc).splitlines()[0])}")]
    except Exception as exc:  # referencing errors and the like: never crash a check
        return [(base, f"could not validate against the provider schema: {_short(str(exc))}")]
    return [(_error_path(base, e), _short(e.message)) for e in errors[:20]]


# ---------------------------------------------------------------------------
# Compatibility
# ---------------------------------------------------------------------------


@dataclass
class Finding:
    """One compatibility problem (``error``) or risk (``warning``) for one interaction.

    ``location`` is the part of the exchange (``operation``, ``request.query``, ``request.body``,
    ``response.status``, ``response.body`` ...), ``path`` the JSON path inside it, such as
    ``$.body.items[*].price``, and ``rule`` a short machine-readable reason.
    """

    severity: str
    interaction_id: str
    location: str
    path: str
    message: str
    rule: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "interaction_id": self.interaction_id,
            "location": self.location,
            "path": self.path,
            "message": self.message,
            "rule": self.rule,
        }

    def __str__(self) -> str:
        return f"{self.severity.upper()} {self.interaction_id} [{self.location}] {self.path}: {self.message}"


@dataclass
class CompatibilityReport:
    """The result of :func:`check_compatibility`. ``compatible`` is True when there are no errors."""

    consumer: str
    provider: str
    findings: list[Finding]
    checked: int
    skipped: list[str] = field(default_factory=list)
    interactions: list[str] = field(default_factory=list)
    spec_title: str = ""

    @property
    def compatible(self) -> bool:
        """True when no finding is an error."""
        return not self.errors

    @property
    def errors(self) -> list[Finding]:
        """Findings that make the contract incompatible."""
        return [f for f in self.findings if f.severity == "error"]

    @property
    def warnings(self) -> list[Finding]:
        """Risks that do not fail the check."""
        return [f for f in self.findings if f.severity == "warning"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "consumer": self.consumer,
            "provider": self.provider,
            "spec_title": self.spec_title,
            "compatible": self.compatible,
            "checked": self.checked,
            "errors": len(self.errors),
            "warnings": len(self.warnings),
            "findings": [f.to_dict() for f in self.findings],
            "skipped": list(self.skipped),
        }

    def _headline(self) -> str:
        verdict = "COMPATIBLE" if self.compatible else "INCOMPATIBLE"
        return (
            f"OpenAPI compatibility {self.consumer} -> {self.provider}: {verdict} "
            f"({self.checked} interaction(s) checked, {len(self.errors)} error(s), {len(self.warnings)} warning(s))"
        )

    def to_text(self) -> str:
        lines = [self._headline()]
        for finding in self.findings:
            lines.append(
                f"  {finding.severity.upper():7} {finding.interaction_id} [{finding.location}] {finding.path}: "
                f"{finding.message}"
            )
        for note in self.skipped:
            lines.append(f"  SKIPPED {note}")
        return "\n".join(lines)

    def to_markdown(self) -> str:
        lines = [f"### {self._headline()}", ""]
        if self.findings:
            lines += ["| Severity | Interaction | Location | Path | Problem |", "|---|---|---|---|---|"]
            for f in self.findings:
                lines.append(
                    f"| {f.severity} | `{f.interaction_id}` | {f.location} | `{f.path}` | {_md(f.message)} |"
                )
        else:
            lines.append("No problems found.")
        if self.skipped:
            lines += ["", "Skipped: " + "; ".join(self.skipped)]
        return "\n".join(lines) + "\n"

    def to_junit_xml(self) -> str:
        cases = []
        ids = self.interactions or sorted({f.interaction_id for f in self.findings})
        for interaction_id in ids:
            errors = [f for f in self.errors if f.interaction_id == interaction_id]
            cases.append(
                JUnitCase(
                    name=interaction_id,
                    classname=f"openapi.{self.consumer}.{self.provider}",
                    failure_message=f"{len(errors)} compatibility error(s)" if errors else None,
                    failure_text="\n".join(f"[{f.location}] {f.path}: {f.message}" for f in errors),
                )
            )
        return junit_xml(f"OpenAPI compatibility {self.consumer} -> {self.provider}", cases)


def _md(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


@dataclass
class _View:
    """What a consumer spec says about one value, flattened for comparison with a schema."""

    kind: str | None = None
    nullable: bool = False
    optional: bool = False
    literal: Any = MISSING
    enum: list[Any] | None = None
    fields: dict[str, Any] | None = None
    items: Any = MISSING
    tuple_items: list[Any] | None = None
    variants: list[Any] | None = None
    fmt: str | None = None

    @property
    def accepts_null(self) -> bool:
        return (
            self.nullable
            or self.kind in ("null", "any")
            or self.literal is None
            or (self.enum is not None and None in self.enum)
        )

    def values(self) -> list[Any] | None:
        """The exact values this spec allows, when it restricts them."""
        if self.literal is not MISSING:
            return [self.literal]
        if self.enum is not None:
            return list(self.enum)
        return None


def _view(spec: Any) -> _View:
    if is_matcher(spec):
        view = _View(optional=bool(spec.get("$optional")), nullable=bool(spec.get("$nullable")))
        if "$equals" in spec:
            inner = _view(spec["$equals"]) if not isinstance(spec["$equals"], dict) else _View(kind="object")
            inner.literal = spec["$equals"]
            inner.optional, inner.nullable = view.optional, view.nullable
            return inner
        if "$oneOf" in spec and isinstance(spec["$oneOf"], list):
            view.variants = list(spec["$oneOf"])
            return view
        if "$like" in spec:
            like = spec["$like"]
            if is_matcher(like):
                inner = _view(like)
                inner.optional = inner.optional or view.optional
                inner.nullable = inner.nullable or view.nullable
                return inner
            if isinstance(like, dict):
                view.kind = "object"
                view.fields = {k: (v if is_matcher(v) else {"$like": v}) for k, v in like.items()}
            elif isinstance(like, list):
                view.kind = "array"
                if like:
                    view.items = like[0] if is_matcher(like[0]) else {"$like": like[0]}
                else:
                    view.items = {"$type": "any"}
            elif like is None:
                view.kind = "any"
            else:
                view.kind = "number" if json_type(like) in ("integer", "number") else json_type(like)
            return view
        if isinstance(spec.get("$fields"), dict):
            view.kind = "object"
            view.fields = dict(spec["$fields"])
        if "$eachLike" in spec:
            view.kind = "array"
            view.items = spec["$eachLike"]
        if view.kind is None:
            view.kind = inferred_type(spec)
        if isinstance(spec.get("$enum"), list):
            view.enum = list(spec["$enum"])
            if view.kind is None:
                kinds = {json_type(v) for v in view.enum if v is not None}
                view.kind = kinds.pop() if len(kinds) == 1 else None
        if view.kind == "null":
            view.nullable = True
        view.fmt = spec.get("$format")
        return view
    if isinstance(spec, dict):
        return _View(kind="object", fields=spec)
    if isinstance(spec, list):
        return _View(kind="array", tuple_items=spec)
    return _View(kind=json_type(spec), literal=spec)


def _discriminator_values(view: _View, prop: str) -> list[Any]:
    if view.fields is None or prop not in view.fields:
        return []
    sub = _view(view.fields[prop])
    values = sub.values()
    if values is not None:
        return [v for v in values if v is not None]
    spec = view.fields[prop]
    if is_matcher(spec):
        if "$example" in spec and spec["$example"] is not None:
            return [spec["$example"]]
        if "$like" in spec and isinstance(spec["$like"], (str, int)):
            return [spec["$like"]]
    return []


class _BodyChecker:
    """Compares a consumer spec with a provider schema in one direction."""

    def __init__(self, api: OpenAPI, interaction_id: str, location: str, direction: str) -> None:
        self.api = api
        self.res = api._resolver()
        self.interaction_id = interaction_id
        self.location = location
        self.direction = direction  # "request": consumer sends; "response": consumer reads
        self.findings: list[Finding] = []

    def fork(self) -> _BodyChecker:
        return _BodyChecker(self.api, self.interaction_id, self.location, self.direction)

    def add(self, severity: str, path: str, message: str, rule: str) -> None:
        self.findings.append(Finding(severity, self.interaction_id, self.location, path, message, rule))

    @property
    def error_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == "error")

    def check(self, spec: Any, schema: Any, path: str, guard: frozenset[str] = frozenset(), depth: int = 0) -> None:
        if depth > 32:
            return
        view = _view(spec)
        resolved = self.res.resolve(schema)
        resolved, provider_null = self.res.split_null(resolved)
        if self._polymorphic(spec, view, resolved, path, guard, depth):
            return
        if view.variants is not None:
            self._consumer_variants(view, schema, path, guard, depth)
            return
        types = _types(resolved)
        value_types = None if types is None else types - {"null"}
        scalar = self._response_scalar if self.direction == "response" else self._request_scalar
        if not scalar(view, resolved, value_types, provider_null, path):
            return  # incompatible types: comparing deeper would only add noise
        if view.fields is not None:
            self._object(view, resolved, path, guard, depth)
        if view.items is not MISSING or view.tuple_items is not None:
            items = resolved.get("items")
            if view.items is not MISSING:
                self.check(view.items, items if items is not None else {}, f"{path}[*]", guard, depth + 1)
            else:
                prefix = resolved.get("prefixItems") if isinstance(resolved.get("prefixItems"), list) else []
                for index, item in enumerate(view.tuple_items or []):
                    sub = prefix[index] if index < len(prefix) else (items if items is not None else {})
                    self.check(item, sub, child_path(path, index), guard, depth + 1)

    # -- scalars -------------------------------------------------------------

    def _response_scalar(
        self, view: _View, schema: dict[str, Any], value_types: set[str] | None, provider_null: bool, path: str
    ) -> bool:
        if provider_null and not view.accepts_null:
            self.add(
                "error",
                path,
                "the provider may return null here but the consumer does not accept null "
                "(mark the field $nullable in the contract, or make it non-nullable in the OpenAPI)",
                "nullable",
            )
        if view.kind not in (None, "any") and value_types:
            bad = sorted(t for t in value_types if not _accepts(view.kind, t))
            if bad:
                self.add(
                    "error",
                    path,
                    f"type mismatch: the provider documents {_fmt_types(value_types)}, "
                    f"but the consumer expects {view.kind}",
                    "type",
                )
                return False
        provider_values = _schema_values(schema)
        consumer_values = view.values()
        if view.literal is not MISSING and view.literal is not None:
            if provider_values is not None and view.literal not in provider_values:
                self.add(
                    "error",
                    path,
                    f"the consumer expects exactly {json.dumps(view.literal)}, but the provider only returns "
                    f"{json.dumps(provider_values)}",
                    "enum",
                )
        elif consumer_values is not None:
            if provider_values is not None:
                extra = [v for v in provider_values if v not in consumer_values and v is not None]
                if extra:
                    self.add(
                        "error",
                        path,
                        f"the provider may return {json.dumps(extra)}, which the consumer does not accept "
                        f"(consumer accepts {json.dumps(consumer_values)})",
                        "enum",
                    )
            else:
                self.add(
                    "warning",
                    path,
                    f"the consumer only accepts {json.dumps(consumer_values)}, but the provider does not restrict "
                    "the values it returns",
                    "enum",
                )
        provider_format = schema.get("format")
        if view.fmt and provider_format and provider_format != view.fmt:
            self.add(
                "warning",
                path,
                f"the consumer expects format {view.fmt}, the provider documents format {provider_format}",
                "format",
            )
        return True

    def _request_scalar(
        self, view: _View, schema: dict[str, Any], value_types: set[str] | None, provider_null: bool, path: str
    ) -> bool:
        if view.accepts_null and view.kind != "any" and not provider_null and value_types:
            self.add(
                "error",
                path,
                "the consumer may send null here but the provider does not accept null",
                "nullable",
            )
        if view.kind not in (None, "any", "null") and value_types and not any(
            _accepts(t, view.kind) for t in value_types
        ):
            self.add(
                "error",
                path,
                f"type mismatch: the consumer sends {view.kind}, but the provider accepts {_fmt_types(value_types)}",
                "type",
            )
            return False
        provider_values = _schema_values(schema)
        if provider_values is not None:
            consumer_values = view.values()
            if consumer_values is not None:
                rejected = [v for v in consumer_values if v not in provider_values and v is not None]
                if rejected:
                    self.add(
                        "error",
                        path,
                        f"the consumer may send {json.dumps(rejected)}, which the provider does not accept "
                        f"(provider accepts {json.dumps(provider_values)})",
                        "enum",
                    )
            elif view.kind not in ("object", "array"):
                self.add(
                    "warning",
                    path,
                    f"the consumer may send any {view.kind or 'value'}, but the provider only accepts "
                    f"{json.dumps(provider_values)}",
                    "enum",
                )
        provider_format = schema.get("format")
        if provider_format in FORMATS and view.fmt != provider_format and view.literal is MISSING:
            self.add(
                "warning",
                path,
                f"the provider expects format {provider_format}, the consumer "
                + (f"declares format {view.fmt}" if view.fmt else "does not declare a format"),
                "format",
            )
        return True

    # -- objects -------------------------------------------------------------

    def _object(self, view: _View, schema: dict[str, Any], path: str, guard: frozenset[str], depth: int) -> None:
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        required = [r for r in schema.get("required") or [] if isinstance(r, str)]
        fields = view.fields or {}
        if self.direction == "request":
            for name in required:
                if name in props and self.res.resolve(props[name]).get("readOnly"):
                    continue
                sub = child_path(path, name)
                if name not in fields:
                    self.add(
                        "error",
                        sub,
                        f"the provider requires field '{name}', but the consumer never sends it",
                        "required",
                    )
                elif is_optional(fields[name]):
                    self.add(
                        "error",
                        sub,
                        f"the provider requires field '{name}', but the consumer may omit it ($optional)",
                        "required",
                    )
        for name, field_spec in fields.items():
            sub = child_path(path, name)
            optional = is_optional(field_spec)
            if name in props:
                if self.direction == "response":
                    prop = self.res.resolve(props[name])
                    if prop.get("writeOnly"):
                        self.add(
                            "error",
                            sub,
                            f"field '{name}' is writeOnly in the provider schema, so it is never returned",
                            "write-only",
                        )
                        continue
                    if not optional and name not in required:
                        self.add(
                            "error",
                            sub,
                            f"the provider may omit '{name}': the consumer requires it, but the provider schema "
                            "does not list it as required (mark it $optional in the contract, or required in the "
                            "OpenAPI)",
                            "provider-may-omit",
                        )
                self.check(field_spec, props[name], sub, guard, depth + 1)
                continue
            extra = _extra_schema(schema, name)
            if extra is False:
                if self.direction == "request":
                    self.add(
                        "error",
                        sub,
                        f"the provider rejects field '{name}' (not documented and additionalProperties is false)",
                        "undocumented-field",
                    )
                else:
                    self._undocumented_response(name, sub, optional)
            elif extra is not None:
                if self.direction == "response" and not optional:
                    self.add(
                        "error",
                        sub,
                        f"the provider may omit '{name}': it is only covered by additionalProperties/"
                        "patternProperties, never required",
                        "provider-may-omit",
                    )
                self.check(field_spec, extra, sub, guard, depth + 1)
            elif self.direction == "request":
                self.add(
                    "warning",
                    sub,
                    f"field '{name}' is not documented by the provider; it will probably be ignored",
                    "undocumented-field",
                )
            else:
                self._undocumented_response(name, sub, optional)

    def _undocumented_response(self, name: str, path: str, optional: bool) -> None:
        if optional:
            self.add(
                "warning",
                path,
                f"the consumer reads optional field '{name}', which the provider does not document "
                "(it may never be present)",
                "undocumented-field",
            )
        else:
            self.add(
                "error",
                path,
                f"the consumer needs field '{name}', but the provider does not document it",
                "undocumented-field",
            )

    # -- oneOf / anyOf -------------------------------------------------------

    def _polymorphic(
        self, spec: Any, view: _View, schema: dict[str, Any], path: str, guard: frozenset[str], depth: int
    ) -> bool:
        keyword = "oneOf" if isinstance(schema.get("oneOf"), list) else "anyOf" if isinstance(schema.get("anyOf"), list) else None
        disc = schema.get("discriminator") if isinstance(schema.get("discriminator"), dict) else None
        prop = disc.get("propertyName") if disc else None
        if keyword is None:
            # allOf-style polymorphism: the base schema carries the discriminator mapping
            if not (isinstance(prop, str) and isinstance(disc.get("mapping"), dict) and view.fields is not None):
                return False
            handled = False
            for value in _discriminator_values(view, prop):
                target = disc["mapping"].get(str(value))
                if isinstance(target, str) and target not in guard:
                    self.check(spec, {"$ref": target}, path, guard | {target}, depth + 1)
                    handled = True
            return handled
        variants = [v for v in schema[keyword] if v is not None]
        base = {k: v for k, v in schema.items() if k not in (keyword, "discriminator")}
        has_base = any(k in base for k in ("properties", "required", "type", "additionalProperties"))

        def effective(variant: Any) -> Any:
            return {"allOf": [base, variant]} if has_base else variant

        names = [self._variant_name(v, i) for i, v in enumerate(variants)]
        if isinstance(prop, str) and view.fields is not None:
            values = _discriminator_values(view, prop)
            if values:
                for value in values:
                    chosen = self._select_variant(variants, disc or {}, prop, value)
                    if chosen is None:
                        mapping = list((disc or {}).get("mapping") or {})
                        self.add(
                            "error",
                            child_path(path, prop),
                            f"discriminator '{prop}' value {json.dumps(value)} does not select any {keyword} variant "
                            f"(mapping keys: {mapping or 'none'}; schema names: {names})",
                            "discriminator",
                        )
                        continue
                    ref = chosen.get("$ref") if isinstance(chosen, dict) else None
                    self.check(spec, effective(chosen), path, guard | ({ref} if ref else set()), depth + 1)
                return True
        outcomes: list[tuple[str, list[Finding], int]] = []
        for name, variant in zip(names, variants, strict=True):
            sub = self.fork()
            sub.check(spec, effective(variant), path, guard, depth + 1)
            outcomes.append((name, sub.findings, sub.error_count))
        good = [o for o in outcomes if o[2] == 0]
        if good:
            self.findings.extend(good[0][1])
            if self.direction == "response" and len(good) < len(outcomes):
                bad = [o[0] for o in outcomes if o[2]]
                self.add(
                    "warning",
                    path,
                    f"the consumer can read {keyword} variant(s) {[o[0] for o in good]} but not {bad}; "
                    "the provider may return those",
                    "variant",
                )
            return True
        closest = min(outcomes, key=lambda o: o[2]) if outcomes else ("", [], 0)
        self.add(
            "error",
            path,
            f"the consumer is not compatible with any {keyword} variant {names}; closest is {closest[0]}",
            "variant",
        )
        self.findings.extend(closest[1])
        return True

    def _variant_name(self, variant: Any, index: int) -> str:
        if isinstance(variant, dict) and isinstance(variant.get("$ref"), str):
            return _ref_name(variant["$ref"])
        resolved = self.res.resolve(variant)
        return str(resolved.get("title") or f"variant {index + 1}")

    def _select_variant(self, variants: list[Any], disc: dict[str, Any], prop: str, value: Any) -> Any:
        key = str(value).lower() if isinstance(value, bool) else str(value)
        mapping = disc.get("mapping") if isinstance(disc.get("mapping"), dict) else {}
        if key in mapping and isinstance(mapping[key], str):
            target = mapping[key]
            for variant in variants:
                if isinstance(variant, dict) and variant.get("$ref") == target:
                    return variant
            return {"$ref": target}
        for variant in variants:  # implicit value: the schema name
            if isinstance(variant, dict) and isinstance(variant.get("$ref"), str) and _ref_name(variant["$ref"]) == key:
                return variant
        for variant in variants:  # implicit value: the variant pins the property with const/enum
            props = self.res.resolve(variant).get("properties")
            if isinstance(props, dict) and prop in props:
                pinned = _schema_values(self.res.resolve(props[prop]))
                if pinned is not None and value in pinned:
                    return variant
        return None

    def _consumer_variants(self, view: _View, schema: Any, path: str, guard: frozenset[str], depth: int) -> None:
        outcomes = []
        for index, variant in enumerate(view.variants or []):
            sub = self.fork()
            sub.check(variant, schema, path, guard, depth + 1)
            outcomes.append((index + 1, sub.findings, sub.error_count))
        if self.direction == "request":
            for index, findings, errors in outcomes:
                if errors:
                    self.add(
                        "error",
                        path,
                        f"the consumer may send $oneOf shape {index}, which the provider does not accept",
                        "variant",
                    )
                self.findings.extend(findings)
            return
        good = [o for o in outcomes if o[2] == 0]
        if good:
            self.findings.extend(good[0][1])
            return
        if outcomes:
            closest = min(outcomes, key=lambda o: o[2])
            self.add(
                "error",
                path,
                f"none of the consumer's $oneOf shapes can read what the provider returns; closest is shape {closest[0]}",
                "variant",
            )
            self.findings.extend(closest[1])


def _schema_values(schema: dict[str, Any]) -> list[Any] | None:
    if "const" in schema:
        return [schema["const"]]
    if isinstance(schema.get("enum"), list):
        return list(schema["enum"])
    return None


def _extra_schema(schema: dict[str, Any], name: str) -> Any:
    """The schema that covers an undeclared property: patternProperties, additionalProperties, or False."""
    patterns = schema.get("patternProperties")
    if isinstance(patterns, dict):
        for pattern, sub in patterns.items():
            try:
                if re.search(pattern, name):
                    return sub
            except re.error:
                continue
    if _closed(schema):
        return False
    extra = schema.get("additionalProperties")
    if isinstance(extra, dict) and extra:
        return extra
    return None


def _related(first: str, second: str) -> bool:
    a = re.sub(r"\[\d+\]", "[*]", first)
    b = re.sub(r"\[\d+\]", "[*]", second)
    return a == b or a.startswith((b + ".", b + "[")) or b.startswith((a + ".", a + "["))


def _content_type(headers: dict[str, Any], default: str = "application/json") -> str:
    for name, value in headers.items():
        if str(name).lower() == "content-type":
            example = example_of(value)
            if isinstance(example, str) and example:
                return example
    return default


def _coerce(value: Any, types: set[str]) -> Any:
    if not isinstance(value, str):
        return value
    if "integer" in types:
        try:
            return int(value)
        except ValueError:
            pass
    if "number" in types:
        try:
            return float(value)
        except ValueError:
            pass
    if "boolean" in types and value.lower() in ("true", "false"):
        return value.lower() == "true"
    return value


class _InteractionChecker:
    def __init__(self, api: OpenAPI, interaction: Interaction) -> None:
        self.api = api
        self.res = api._resolver()
        self.it = interaction
        self.findings: list[Finding] = []

    def add(self, severity: str, location: str, path: str, message: str, rule: str) -> None:
        self.findings.append(Finding(severity, self.it.id, location, path, message, rule))

    def run(self) -> list[Finding]:
        req, res = self.it.request, self.it.response
        concrete = req.example_path
        op = self.api.find_operation(req.method, concrete)
        if op is None:
            others = self.api.operations_for_path(concrete)
            if others:
                methods = ", ".join(sorted({o.method for o in others}))
                message = (
                    f"{req.method} is not documented for {others[0].path_template} (documented methods: {methods})"
                )
            else:
                message = f"no documented operation matches {req.method} {concrete}"
            self.add("error", "operation", "$.path", message, "missing-operation")
            return self.findings
        self._path_params(op, concrete)
        self._query(op)
        self._headers(op)
        self._request_body(op)
        found = self.api.response_for(op, res.status)
        if found is None:
            documented = ", ".join(op.responses) or "none"
            self.add(
                "error",
                "response.status",
                "$.status",
                f"status {res.status} is not documented for {op.label} (documented: {documented})",
                "undocumented-status",
            )
        else:
            self._response_body(op, found[0], found[1])
        return self.findings

    def _param_problems(self, param: dict[str, Any], value: Any) -> list[str]:
        schema = param.get("schema")
        if not isinstance(schema, dict) or value is MISSING:
            return []
        converted = self.api._convert(schema)
        resolved = self.res.resolve(converted)
        types = _types(resolved) or set()
        if "array" in types:
            items = self.res.resolve(resolved.get("items") or {})
            item_types = _types(items) or set()
            values = value if isinstance(value, list) else str(value).split(",")
            instance: Any = [_coerce(v, item_types) for v in values]
        else:
            instance = _coerce(value[0] if isinstance(value, list) and value else value, types)
        return [m for _, m in _validation_problems(self.res, converted, instance, "$")]

    def _path_params(self, op: Operation, concrete: str) -> None:
        values = op.match_path(concrete) or {}
        if not values:
            for base in self.api._base_paths():
                if concrete.startswith(base):
                    values = op.match_path(concrete[len(base) :] or "/") or {}
        documented = {p.get("name"): p for p in op.params("path")}
        for name, raw in values.items():
            param = documented.get(name)
            if param is None:
                continue
            for problem in self._param_problems(param, raw):
                self.add(
                    "error",
                    "request.path",
                    child_path("$.path", name),
                    f"path parameter '{name}' = {raw!r} is not accepted by the provider: {problem}",
                    "parameter",
                )

    def _query(self, op: Operation) -> None:
        documented = {p.get("name"): p for p in op.params("query")}
        sent = self.it.request.example_query()
        for name, param in documented.items():
            if param.get("required") and name not in sent:
                self.add(
                    "error",
                    "request.query",
                    child_path("$.query", str(name)),
                    f"the provider requires query parameter '{name}', but the consumer does not send it",
                    "required-parameter",
                )
        for name, value in sent.items():
            param = documented.get(name)
            if param is None:
                self.add(
                    "warning",
                    "request.query",
                    child_path("$.query", name),
                    f"query parameter '{name}' is not documented by the provider",
                    "undocumented-parameter",
                )
                continue
            for problem in self._param_problems(param, value):
                self.add(
                    "error",
                    "request.query",
                    child_path("$.query", name),
                    f"query parameter '{name}' = {value!r} is not accepted by the provider: {problem}",
                    "parameter",
                )

    def _headers(self, op: Operation) -> None:
        sent = {str(k).lower() for k in self.it.request.headers}
        for param in op.params("header"):
            name = str(param.get("name", ""))
            if param.get("required") and name.lower() not in sent and name.lower() not in (
                "accept",
                "content-type",
                "authorization",
            ):
                self.add(
                    "warning",
                    "request.headers",
                    child_path("$.headers", name),
                    f"the provider requires header '{name}', which the contract does not send "
                    "(fine if the verifier adds it with extra headers)",
                    "required-parameter",
                )

    def _request_body(self, op: Operation) -> None:
        req = self.it.request
        body_spec = op.request_body
        if req.body is MISSING:
            if body_spec and body_spec.get("required"):
                self.add(
                    "error",
                    "request.body",
                    "$.body",
                    f"the provider requires a request body for {op.label}, but the consumer sends none",
                    "required-body",
                )
            return
        if not body_spec:
            self.add(
                "warning",
                "request.body",
                "$.body",
                f"the consumer sends a body, but {op.label} documents no request body",
                "undocumented-body",
            )
            return
        content_type = _content_type(req.headers)
        content = body_spec.get("content")
        media = _pick_media(content, content_type)
        if media is None:
            accepted = ", ".join(content) if isinstance(content, dict) and content else "none documented"
            self.add(
                "error",
                "request.body",
                "$.body",
                f"the provider does not accept content type {content_type} for {op.label} (accepts: {accepted})",
                "media-type",
            )
            return
        schema = media[1].get("schema") if isinstance(media[1], dict) else None
        if not isinstance(schema, dict):
            return
        self._body(req.body, req.example_body(), schema, "request.body", "request", _is_json_media(media[0]))

    def _response_body(self, op: Operation, key: str, response: dict[str, Any]) -> None:
        res = self.it.response
        if res.body is MISSING:
            return
        content = response.get("content")
        if not isinstance(content, dict) or not content:
            self.add(
                "error",
                "response.body",
                "$.body",
                f"the consumer expects a body, but response {key} of {op.label} documents no content",
                "undocumented-body",
            )
            return
        content_type = _content_type(res.headers)
        media = _pick_media(content, content_type)
        if media is None:
            self.add(
                "error",
                "response.body",
                "$.body",
                f"response {key} of {op.label} does not document content type {content_type} "
                f"(documents: {', '.join(content)})",
                "media-type",
            )
            return
        schema = media[1].get("schema") if isinstance(media[1], dict) else None
        if not isinstance(schema, dict):
            return
        self._body(res.body, res.example_body(), schema, "response.body", "response", _is_json_media(media[0]))

    def _body(self, spec: Any, example: Any, schema: dict[str, Any], location: str, direction: str, is_json: bool) -> None:
        converted = self.api._convert(schema)
        checker = _BodyChecker(self.api, self.it.id, location, direction)
        checker.check(spec, converted, "$.body")
        self.findings.extend(checker.findings)
        if example is MISSING or not is_json:
            return
        structural = [f.path for f in checker.findings if f.severity == "error"]
        what = "request body example" if direction == "request" else "consumer's response example"
        # A consumer lists only the response fields it reads, so its example is checked for types,
        # enums, formats and bounds but not for completeness ("provider may omit" covers required).
        problems = _validation_problems(self.res, converted, example, "$.body", ignore_required=direction == "response")
        if direction == "response":
            # the example shows one shape of a consumer $oneOf; the structural check already covered all of them
            structural += [child for child, sub in walk_fields(spec, "$.body") if is_matcher(sub) and "$oneOf" in sub]
        for path, message in problems:
            if any(_related(path, other) for other in structural):
                continue
            self.add("error", location, path, f"the {what} does not validate against the provider schema: {message}", "schema")


def check_compatibility(contract: Contract, spec: OpenAPI | dict[str, Any] | str | Path) -> CompatibilityReport:
    """Check every HTTP interaction of ``contract`` against the provider's OpenAPI, in both directions.

    Requests: what the consumer sends must be accepted (required fields, types, enums, nulls,
    ``additionalProperties``). Responses: what the provider may return must be readable by the
    consumer (fields the provider may omit, wider types, extra enum values, nulls). Message
    interactions are listed in ``skipped`` because OpenAPI does not describe them.
    """
    api = OpenAPI.from_source(spec)
    findings: list[Finding] = []
    for interaction in contract.interactions:
        try:
            findings.extend(_InteractionChecker(api, interaction).run())
        except OpenAPIError as exc:
            findings.append(Finding("error", interaction.id, "operation", "$", f"cannot check: {exc}", "spec-error"))
        except Exception as exc:  # fail closed: anything unexpected makes the interaction incompatible
            findings.append(
                Finding("error", interaction.id, "operation", "$",
                        f"could not check this interaction ({type(exc).__name__}: {_short(str(exc), 160)}); "
                        "treating it as incompatible", "internal-error")
            )
    skipped = [f"message '{m.id}': OpenAPI does not describe async messages" for m in contract.messages]
    return CompatibilityReport(
        consumer=contract.consumer,
        provider=contract.provider,
        findings=findings,
        checked=len(contract.interactions),
        skipped=skipped,
        interactions=[i.id for i in contract.interactions],
        spec_title=api.title,
    )


# ---------------------------------------------------------------------------
# Drift
# ---------------------------------------------------------------------------


@dataclass
class DriftFinding:
    """One place where the running provider no longer matches its OpenAPI document."""

    severity: str
    method: str
    path: str
    status: int | None
    message: str
    details: list[str] = field(default_factory=list)
    url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "method": self.method,
            "path": self.path,
            "status": self.status,
            "message": self.message,
            "details": list(self.details),
            "url": self.url,
        }


@dataclass
class DriftReport:
    """The result of :func:`drift_check`. ``ok`` is True when no finding is an error."""

    base_url: str
    findings: list[DriftFinding]
    checked: int
    skipped: list[str] = field(default_factory=list)
    operations: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when no finding is an error."""
        return not any(f.severity == "error" for f in self.findings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_url": self.base_url,
            "ok": self.ok,
            "checked": self.checked,
            "findings": [f.to_dict() for f in self.findings],
            "skipped": list(self.skipped),
        }

    def _headline(self) -> str:
        verdict = "NO DRIFT" if self.ok else "DRIFT FOUND"
        errors = sum(1 for f in self.findings if f.severity == "error")
        return (
            f"OpenAPI drift check against {self.base_url}: {verdict} ({self.checked} operation(s) called, "
            f"{errors} error(s), {len(self.findings) - errors} warning(s), {len(self.skipped)} skipped)"
        )

    def to_text(self) -> str:
        lines = [self._headline()]
        for f in self.findings:
            status = f" -> {f.status}" if f.status is not None else ""
            lines.append(f"  {f.severity.upper():7} {f.method} {f.path}{status}: {f.message}")
            lines += [f"          - {d}" for d in f.details]
        lines += [f"  SKIPPED {s}" for s in self.skipped]
        return "\n".join(lines)

    def to_markdown(self) -> str:
        lines = [f"### {self._headline()}", ""]
        if self.findings:
            lines += ["| Severity | Operation | Status | Problem |", "|---|---|---|---|"]
            for f in self.findings:
                detail = "<br>".join(_md(d) for d in f.details)
                problem = _md(f.message) + (f"<br>{detail}" if detail else "")
                lines.append(f"| {f.severity} | `{f.method} {f.path}` | {f.status or ''} | {problem} |")
        else:
            lines.append("The provider matches its OpenAPI document.")
        if self.skipped:
            lines += ["", "Skipped: " + "; ".join(self.skipped)]
        return "\n".join(lines) + "\n"

    def to_junit_xml(self) -> str:
        cases = []
        for label in self.operations:
            method, path = label.split(" ", 1)
            errors = [f for f in self.findings if f.severity == "error" and f.method == method and f.path == path]
            cases.append(
                JUnitCase(
                    name=label,
                    classname="openapi.drift",
                    failure_message=errors[0].message if errors else None,
                    failure_text="\n".join(d for f in errors for d in [f.message, *f.details]),
                )
            )
        for note in self.skipped:
            cases.append(JUnitCase(name=note.split(":", 1)[0], classname="openapi.drift", skipped=note))
        return junit_xml(f"OpenAPI drift {self.base_url}", cases)


def _param_example(api: OpenAPI, param: dict[str, Any]) -> Any:
    """An example value for a parameter, or MISSING."""
    if "example" in param:
        return param["example"]
    examples = param.get("examples")
    if isinstance(examples, dict):
        for example in examples.values():
            example = api.deref(example)
            if isinstance(example, dict) and "value" in example:
                return example["value"]
    schema = api._resolver().resolve(api._convert(param.get("schema") or {}))
    if isinstance(schema.get("examples"), list) and schema["examples"]:
        return schema["examples"][0]
    if "default" in schema:
        return schema["default"]
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        return schema["enum"][0]
    return MISSING


def _param_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _media_example(api: OpenAPI, media: dict[str, Any]) -> Any:
    if "example" in media:
        return media["example"]
    examples = media.get("examples")
    if isinstance(examples, dict):
        for example in examples.values():
            example = api.deref(example)
            if isinstance(example, dict) and "value" in example:
                return example["value"]
    schema = media.get("schema")
    if isinstance(schema, dict):
        return example_of(schema_to_spec(schema, api, direction="request"))
    return MISSING


def _undocumented_fields(res: _Resolver, schema: Any, value: Any, path: str, out: list[str], depth: int = 0) -> None:
    if depth > 40:
        return
    resolved, _ = res.split_null(res.resolve(schema))
    for keyword in ("oneOf", "anyOf"):
        variants = resolved.get(keyword)
        if isinstance(variants, list):
            base = {k: v for k, v in resolved.items() if k not in (keyword, "discriminator")}
            for variant in variants:
                candidate = {"allOf": [base, variant]} if base else variant
                if not _validation_problems(res, candidate, value, "$"):
                    _undocumented_fields(res, candidate, value, path, out, depth + 1)
                    return
            return
    if isinstance(value, dict):
        props = resolved.get("properties") if isinstance(resolved.get("properties"), dict) else None
        if props is None:
            return
        for key, item in value.items():
            if key in props:
                _undocumented_fields(res, props[key], item, child_path(path, key), out, depth + 1)
            elif _extra_schema(resolved, key) is None:
                found = re.sub(r"\[\d+\]", "[*]", child_path(path, key))
                if found not in out:
                    out.append(found)
    elif isinstance(value, list):
        items = resolved.get("items")
        if isinstance(items, dict):
            for index, item in enumerate(value):
                _undocumented_fields(res, items, item, child_path(path, index), out, depth + 1)


def drift_check(
    spec: OpenAPI | dict[str, Any] | str | Path,
    base_url: str,
    *,
    headers: dict[str, str] | None = None,
    include_unsafe: bool = False,
    timeout: float = 10.0,
) -> DriftReport:
    """Call the running provider for each documented operation and report where it drifted from the spec.

    GET operations are called (others only with ``include_unsafe``). Path, query and header
    parameters are filled from ``example``/``examples``/schema ``example``/``default``/the first
    ``enum`` value; operations with a required parameter and no example are skipped. Each
    response must have a documented status and validate against its documented schema. Fields
    the response contains but the schema does not describe are reported as warnings.
    """
    api = OpenAPI.from_source(spec)
    res = api._resolver()
    findings: list[DriftFinding] = []
    skipped: list[str] = []
    called: list[str] = []
    with httpx.Client(base_url=base_url.rstrip("/"), headers=headers or {}, timeout=timeout) as client:
        for op in api.operations():
            if op.method not in ("GET", "HEAD") and not include_unsafe:
                skipped.append(f"{op.label}: not called (unsafe method; pass include_unsafe to call it)")
                continue
            try:
                prepared = _prepare_call(api, op)
            except Exception as exc:  # a malformed operation is reported, never a crash
                skipped.append(f"{op.label}: cannot build a request ({type(exc).__name__}: {_short(str(exc), 120)})")
                continue
            if isinstance(prepared, str):
                skipped.append(f"{op.label}: {prepared}")
                continue
            path, params, call_headers, body = prepared
            called.append(op.label)
            url = base_url.rstrip("/") + path
            try:
                kwargs: dict[str, Any] = {"params": params, "headers": call_headers}
                if body is not MISSING:
                    kwargs["json"] = body
                response = client.request(op.method, path, **kwargs)
            except httpx.HTTPError as exc:
                findings.append(
                    DriftFinding(
                        "error", op.method, op.path_template, None, f"provider not reachable at {url}: {exc}", [], url
                    )
                )
                continue
            try:
                findings += _check_drift_response(api, res, op, response, url)
            except Exception as exc:  # fail closed: a response we could not check is drift
                findings.append(
                    DriftFinding("error", op.method, op.path_template, response.status_code,
                                 f"could not check the response ({type(exc).__name__}: {_short(str(exc), 160)})", [], url)
                )
    return DriftReport(base_url=base_url, findings=findings, checked=len(called), skipped=skipped, operations=called)


def _prepare_call(api: OpenAPI, op: Operation) -> str | tuple[str, dict[str, Any], dict[str, str], Any]:
    path = op.path_template
    params: dict[str, Any] = {}
    call_headers: dict[str, str] = {}
    for param in op.parameters:
        location = param.get("in")
        required = bool(param.get("required")) or location == "path"
        if not required:
            continue
        value = _param_example(api, param)
        if value is MISSING:
            return f"required {location} parameter '{param.get('name')}' has no example, default or enum"
        name = str(param.get("name"))
        if location == "path":
            path = path.replace("{" + name + "}", quote(_param_text(value), safe=""))
        elif location == "query":
            params[name] = [_param_text(v) for v in value] if isinstance(value, list) else _param_text(value)
        elif location == "header":
            call_headers[name] = _param_text(value)
    if "{" in path:
        return "path parameters without a documented parameter or example"
    body: Any = MISSING
    if op.method not in ("GET", "HEAD") and op.request_body and op.request_body.get("required"):
        media = _pick_media(op.request_body.get("content"), "application/json")
        if media is None or not isinstance(media[1], dict):
            return "required request body has no JSON media type"
        body = _media_example(api, media[1])
        if body is MISSING:
            return "required request body has no example or schema"
    return path, params, call_headers, body


def _check_drift_response(
    api: OpenAPI, res: _Resolver, op: Operation, response: httpx.Response, url: str
) -> list[DriftFinding]:
    status = response.status_code
    found = api.response_for(op, status)
    if found is None:
        documented = ", ".join(op.responses) or "none"
        return [
            DriftFinding(
                "error",
                op.method,
                op.path_template,
                status,
                f"status {status} is not documented (documented: {documented})",
                [_short(response.text, 300)] if response.text else [],
                url,
            )
        ]
    key, documented_response = found
    content = documented_response.get("content")
    content_type = response.headers.get("content-type", "")
    raw = response.content
    if not isinstance(content, dict) or not content:
        if raw and op.method != "HEAD":
            return [
                DriftFinding(
                    "warning",
                    op.method,
                    op.path_template,
                    status,
                    f"response has a body ({content_type or 'no content type'}) but response {key} documents no content",
                    [],
                    url,
                )
            ]
        return []
    if op.method == "HEAD":
        return []
    media = _pick_media(content, content_type or "application/json")
    if media is None:
        return [
            DriftFinding(
                "error",
                op.method,
                op.path_template,
                status,
                f"content type {content_type or '(none)'} is not documented for response {key} "
                f"(documented: {', '.join(content)})",
                [],
                url,
            )
        ]
    schema = media[1].get("schema") if isinstance(media[1], dict) else None
    if not isinstance(schema, dict) or not _is_json_media(media[0]):
        return []
    if not raw:
        return [
            DriftFinding("error", op.method, op.path_template, status, "response body is empty but a schema is documented", [], url)
        ]
    try:
        body = json.loads(raw)
    except ValueError:
        return [
            DriftFinding(
                "error", op.method, op.path_template, status, "response body is not valid JSON", [_short(response.text, 200)], url
            )
        ]
    converted = api._convert(schema)
    out: list[DriftFinding] = []
    problems = _validation_problems(res, converted, body, "$")
    if problems:
        out.append(
            DriftFinding(
                "error",
                op.method,
                op.path_template,
                status,
                f"response body does not match the documented schema ({len(problems)} problem(s))",
                [f"{p}: {m}" for p, m in problems],
                url,
            )
        )
    extra: list[str] = []
    _undocumented_fields(res, converted, body, "$", extra)
    if extra:
        out.append(
            DriftFinding(
                "warning",
                op.method,
                op.path_template,
                status,
                f"response contains {len(extra)} field(s) the OpenAPI document does not describe",
                extra,
                url,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------


def _slug(text: str) -> str:
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", text)
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "operation"


def _anchored(pattern: str) -> str:
    """JSON Schema ``pattern`` searches; ``$regex`` must match the whole string."""
    starts = pattern.startswith("^")
    ends = pattern.endswith("$") and not pattern.endswith("\\$")
    if starts and ends:
        return pattern
    core = pattern[1 if starts else 0 : len(pattern) - 1 if ends else len(pattern)]
    return f"(?s){'' if starts else '.*'}(?:{core}){'' if ends else '.*'}"


class _SpecBuilder:
    def __init__(self, api: OpenAPI, direction: str) -> None:
        self.api = api
        self.res = api._resolver()
        self.direction = direction

    def build(self, schema: Any, stack: tuple[str, ...] = (), depth: int = 0) -> Any:
        if depth > 16:
            return {"$type": "any", "$description": "schema nested too deeply to convert"}
        if isinstance(schema, dict) and isinstance(schema.get("$ref"), str):
            ref = schema["$ref"]
            if ref in stack:
                return {"$type": "any", "$description": f"recursive reference to {_ref_name(ref)}"}
            stack = (*stack, ref)
        resolved = self.res.resolve(schema)
        if _types(resolved) == {"null"}:
            return {"$type": "null"}
        resolved, nullable = self.res.split_null(resolved)
        keyword = "oneOf" if isinstance(resolved.get("oneOf"), list) else "anyOf" if isinstance(resolved.get("anyOf"), list) else None
        if keyword:
            out: dict[str, Any] = {"$oneOf": self._variants(resolved, keyword, stack, depth)}
            if nullable:
                out["$nullable"] = True
            return out
        if "const" in resolved:
            out = {"$equals": resolved["const"]}
            return _with_null(out, nullable)
        types = (_types(resolved) or set()) - {"null"}
        if len(types) > 1:
            variants = [_as_matcher(self.build({**resolved, "type": t}, stack, depth + 1)) for t in sorted(types)]
            return _with_null({"$oneOf": variants}, nullable)
        kind = next(iter(types)) if types else None
        if isinstance(resolved.get("enum"), list):
            values = [v for v in resolved["enum"] if v is not None]
            if values:
                out = {"$enum": values}
                self._example(out, resolved)
                return _with_null(out, nullable)
        if kind == "object":
            return self._object(resolved, nullable, stack, depth)
        if kind == "array":
            items = resolved.get("items")
            item_spec = self.build(items, stack, depth + 1) if isinstance(items, dict) else {"$type": "any"}
            out = {"$eachLike": item_spec, "$minItems": int(resolved.get("minItems", 0) or 0)}
            if isinstance(resolved.get("maxItems"), int):
                out["$maxItems"] = resolved["maxItems"]
            return _with_null(out, nullable)
        if kind == "string":
            out = {"$type": "string"}
            if resolved.get("format") in FORMATS:
                out["$format"] = resolved["format"]
            if isinstance(resolved.get("pattern"), str):
                out["$regex"] = _anchored(resolved["pattern"])
            for source, target in (("minLength", "$minLength"), ("maxLength", "$maxLength")):
                if isinstance(resolved.get(source), int):
                    out[target] = resolved[source]
        elif kind in ("integer", "number"):
            out = {"$type": kind}
            self._bounds(out, resolved, kind)
        elif kind == "boolean":
            out = {"$type": "boolean"}
        elif kind == "null":
            return {"$type": "null"}
        else:
            return _with_null({"$type": "any"}, nullable)
        self._example(out, resolved)
        return _with_null(out, nullable)

    def _bounds(self, out: dict[str, Any], schema: dict[str, Any], kind: str) -> None:
        step = 1 if kind == "integer" else 0
        for inclusive, exclusive, target, sign in (
            ("minimum", "exclusiveMinimum", "$min", 1),
            ("maximum", "exclusiveMaximum", "$max", -1),
        ):
            if _both_numbers(schema.get(inclusive), 0):
                out[target] = schema[inclusive]
            elif _both_numbers(schema.get(exclusive), 0):
                out[target] = schema[exclusive] + sign * step
                if kind == "number" and target == "$min":
                    out["$example"] = schema[exclusive] + 1  # $min is inclusive; keep the example valid

    def _example(self, out: dict[str, Any], schema: dict[str, Any]) -> None:
        candidates = []
        if isinstance(schema.get("examples"), list) and schema["examples"]:
            candidates.append(schema["examples"][0])
        if "default" in schema:
            candidates.append(schema["default"])
        for candidate in candidates:
            if candidate is not None and not match_spec(out, candidate):
                out["$example"] = candidate
                return

    def _object(self, schema: dict[str, Any], nullable: bool, stack: tuple[str, ...], depth: int) -> Any:
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        required = set(schema.get("required") or [])
        fields: dict[str, Any] = {}
        for name, prop in props.items():
            resolved = self.res.resolve(prop)
            if self.direction == "request" and resolved.get("readOnly"):
                continue
            if self.direction == "response" and resolved.get("writeOnly"):
                continue
            spec = self.build(prop, stack, depth + 1)
            if name not in required:
                spec = _as_matcher(spec)
                spec["$optional"] = True
            fields[name] = spec
        if not fields:
            return _with_null({"$type": "object"}, nullable)
        closed = _closed(schema)
        if nullable or closed or any(k.startswith("$") for k in fields):
            out: dict[str, Any] = {"$fields": fields}
            if closed:
                out["$strict"] = True
            return _with_null(out, nullable)
        return fields

    def _variants(self, schema: dict[str, Any], keyword: str, stack: tuple[str, ...], depth: int) -> list[Any]:
        base = {k: v for k, v in schema.items() if k not in (keyword, "discriminator")}
        disc = schema.get("discriminator") if isinstance(schema.get("discriminator"), dict) else {}
        prop = disc.get("propertyName")
        mapping = disc.get("mapping") if isinstance(disc.get("mapping"), dict) else {}
        out = []
        for variant in schema[keyword]:
            effective = {"allOf": [base, variant]} if base else variant
            spec = _as_matcher(self.build(effective, stack, depth + 1))
            if isinstance(prop, str) and isinstance(spec.get("$fields"), dict) and prop in spec["$fields"]:
                ref = variant.get("$ref") if isinstance(variant, dict) else None
                values = [k for k, v in mapping.items() if v == ref] if ref else []
                if ref and not values and not mapping:
                    values = [_ref_name(ref)]
                if values:
                    pinned: dict[str, Any] = {"$equals": values[0]} if len(values) == 1 else {"$enum": values}
                    spec["$fields"] = {**spec["$fields"], prop: pinned}
            out.append(spec)
        return out


def _with_null(spec: dict[str, Any], nullable: bool) -> dict[str, Any]:
    if nullable:
        spec["$nullable"] = True
    return spec


def _as_matcher(spec: Any) -> dict[str, Any]:
    if is_matcher(spec):
        return dict(spec)
    if isinstance(spec, dict):
        return {"$fields": spec}
    return {"$equals": spec}


def schema_to_spec(schema: dict[str, Any], api: OpenAPI | dict[str, Any] | str | Path, *, direction: str = "response") -> Any:
    """Turn an OAS / JSON Schema into ContractSentinel matchers.

    Required properties become plain fields, others ``$optional``; ``nullable`` becomes
    ``$nullable``; ``format``, ``pattern``, bounds and ``enum`` map to their matchers;
    ``oneOf``/``anyOf`` become ``$oneOf`` (with the discriminator value pinned per variant);
    recursive references stop with ``$type: any``. ``direction="request"`` drops ``readOnly``
    properties, ``"response"`` drops ``writeOnly`` ones.
    """
    api = OpenAPI.from_source(api)
    try:
        return _SpecBuilder(api, direction).build(api._convert(schema))
    except RecursionError as exc:
        raise OpenAPIError("schema is nested too deeply (or recursive through allOf) to convert") from exc


def _path_matcher(api: OpenAPI, op: Operation) -> tuple[Any, str]:
    regex, names = _template_regex(op.path_template)
    if not names:
        return op.path_template, op.path_template
    params = {p.get("name"): p for p in op.params("path")}
    pattern = ""
    example = ""
    position = 0
    res = api._resolver()
    for found in re.finditer(r"\{([^}/]+)\}", op.path_template):
        literal = op.path_template[position : found.start()]
        pattern += re.escape(literal)
        example += literal
        name = found.group(1)
        param = params.get(name, {})
        schema = res.resolve(api._convert(param.get("schema") or {}))
        kinds = _types(schema) or set()
        value = _param_example(api, param) if param else MISSING
        if "integer" in kinds:
            pattern += r"-?\d+"
            value = 1 if value is MISSING else value
        elif schema.get("format") == "uuid":
            pattern += r"[0-9a-fA-F-]{36}"
            value = _UUID_EXAMPLE if value is MISSING else value
        else:
            pattern += r"[^/]+"
            value = "example" if value is MISSING else value
        example += quote(_param_text(value), safe="")
        position = found.end()
    pattern += re.escape(op.path_template[position:])
    example += op.path_template[position:]
    return {"$regex": f"^{pattern}$", "$example": example}, example


def contract_from_openapi(
    spec: OpenAPI | dict[str, Any] | str | Path,
    consumer: str,
    provider: str,
    *,
    operation_ids: list[str] | None = None,
) -> Contract:
    """Generate a starter contract with one interaction per operation (its first 2xx response).

    Raises :class:`OpenAPIError` if any requested operation id is not in the document.
    """
    api = OpenAPI.from_source(spec)
    ops = api.operations()
    if operation_ids:
        known = {op.operation_id for op in ops}
        unknown = [o for o in operation_ids if o not in known]
        if unknown:
            raise OpenAPIError(f"unknown operationId(s): {', '.join(unknown)} (known: {', '.join(sorted(filter(None, known)))})")
        ops = [op for op in ops if op.operation_id in operation_ids]
    interactions: list[Interaction] = []
    skipped: list[str] = []
    used: set[str] = set()
    for op in ops:
        interaction_id = _slug(op.operation_id or f"{op.method} {op.path_template}")
        base, number = interaction_id, 2
        while interaction_id in used:
            interaction_id = f"{base}-{number}"
            number += 1
        try:
            interactions.append(_interaction_for(api, op, interaction_id))
        except Exception as exc:  # one malformed operation must not sink the whole contract
            skipped.append(f"{op.label}: {type(exc).__name__}: {_short(str(exc), 160)}")
            continue
        used.add(interaction_id)
    metadata: dict[str, Any] = {"generated_from": "openapi", "openapi_title": api.title}
    if skipped:
        metadata["skipped_operations"] = skipped
    info = api.spec.get("info") if isinstance(api.spec.get("info"), dict) else {}
    if info.get("version") is not None:
        metadata["openapi_version"] = str(info["version"])
    return Contract(consumer=consumer, provider=provider, interactions=interactions, metadata=metadata)


def _status_for(op: Operation) -> tuple[int, str | None]:
    numeric = sorted(int(k) for k in op.responses if k.isdigit())
    success = [s for s in numeric if 200 <= s < 300]
    if success:
        return success[0], str(success[0])
    if any(k.upper() == "2XX" for k in op.responses):
        key = next(k for k in op.responses if k.upper() == "2XX")
        return 200, key
    if numeric:
        return numeric[0], str(numeric[0])
    return 200, "default" if "default" in op.responses else None


def _interaction_for(api: OpenAPI, op: Operation, interaction_id: str) -> Interaction:
    res = api._resolver()
    path_spec, _ = _path_matcher(api, op)
    query: dict[str, Any] = {}
    for param in op.params("query"):
        if not param.get("required"):
            continue
        schema = res.resolve(api._convert(param.get("schema") or {}))
        value = _param_example(api, param)
        kinds = _types(schema) or set()
        if isinstance(schema.get("enum"), list) and schema["enum"]:
            query[str(param["name"])] = {"$enum": [_param_text(v) for v in schema["enum"]], "$example": _param_text(schema["enum"][0] if value is MISSING else value)}
        elif kinds & {"integer"}:
            query[str(param["name"])] = {"$regex": r"^-?\d+$", "$example": _param_text(1 if value is MISSING else value)}
        else:
            query[str(param["name"])] = {"$type": "string", "$example": _param_text("example" if value is MISSING else value)}
    headers: dict[str, Any] = {}
    body: Any = MISSING
    if op.request_body:
        media = _pick_media(op.request_body.get("content"), "application/json")
        if media is not None and isinstance(media[1], dict) and isinstance(media[1].get("schema"), dict):
            headers["Content-Type"] = _media_base(media[0])
            body = schema_to_spec(media[1]["schema"], api, direction="request")
    status, key = _status_for(op)
    response_headers: dict[str, Any] = {}
    response_body: Any = MISSING
    if key is not None:
        media = _pick_media(op.responses[key].get("content"), "application/json")
        if media is not None and isinstance(media[1], dict):
            response_headers["Content-Type"] = _media_base(media[0])
            if _is_json_media(media[0]):
                headers["Accept"] = _media_base(media[0])
            if isinstance(media[1].get("schema"), dict):
                response_body = schema_to_spec(media[1]["schema"], api, direction="response")
    description = str(op.raw.get("summary") or op.raw.get("description") or op.label)
    return Interaction(
        id=interaction_id,
        description=description.strip().splitlines()[0] if description.strip() else op.label,
        request=HttpRequest(method=op.method, path=path_spec, query=query, headers=headers, body=body),
        response=HttpResponse(status=status, headers=response_headers, body=response_body),
    )
