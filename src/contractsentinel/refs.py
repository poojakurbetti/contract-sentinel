"""``$ref`` support for contract files: reuse specs within a file and across files.

Three forms are accepted anywhere in a contract (bodies, headers, query values,
whole interactions or messages)::

    $ref: "#/definitions/Product"             # same file (top-level ``definitions``)
    $ref: "schemas/product.yaml"              # a whole other file
    $ref: "common.yaml#/definitions/Money"    # a JSON pointer into another file

Paths are relative to the file that contains the ``$ref``. Keys next to a ``$ref``
(``$optional``, ``$nullable``, ``$description``...) are merged into what it points at::

    discount: {$ref: "#/definitions/Money", $optional: true}

Loading always produces a *bundled* contract with every reference inlined, so the
broker stores a self-contained document and the content hash changes whenever a
referenced file changes. Remote (``http://``) references are refused on purpose:
a contract must not change because a web page did.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from . import matchers

MAX_DEPTH = 64
REF_KEY = "$ref"
_LITERAL_KEYS = frozenset({"$equals", "$like", "$example"})


class RefError(ValueError):
    """A ``$ref`` could not be resolved (missing target, cycle, remote URL, outside the allowed root)."""


def has_refs(data: Any) -> bool:
    """True when ``data`` contains a ``$ref`` that would be resolved (not literal example data)."""
    if isinstance(data, dict):
        if isinstance(data.get(REF_KEY), str):
            return True
        return any(
            has_refs(v) if k != "$fields" else any(has_refs(x) for x in v.values()) if isinstance(v, dict) else False
            for k, v in data.items()
            if k not in _LITERAL_KEYS
        )
    if isinstance(data, list):
        return any(has_refs(v) for v in data)
    return False


def resolve_refs(
    data: Any,
    *,
    base_dir: str | Path | None = None,
    source: str | Path | None = None,
    ref_root: str | Path | None = None,
    parse: Any = None,
) -> Any:
    """Return a copy of ``data`` with every ``$ref`` inlined and top-level ``definitions`` removed.

    ``source`` is the file ``data`` came from (its folder is the base for relative paths);
    ``base_dir`` is used when there is no file (text pasted in, for example). ``ref_root``,
    when set, confines referenced files to that folder (the MCP server uses this).
    ``parse`` turns file text into data (defaults to JSON-then-YAML).
    """
    resolver = _Resolver(
        root=data,
        source=Path(source).resolve() if source else None,
        base_dir=Path(base_dir).resolve() if base_dir else (Path(source).resolve().parent if source else None),
        ref_root=Path(ref_root).resolve() if ref_root else None,
        parse=parse or _default_parse,
    )
    working = copy.deepcopy(data)
    if isinstance(working, dict):
        working.pop("definitions", None)  # only reachable through $ref; not part of the bundled contract
    return resolver.resolve(working, resolver.source, data, ())


class _Resolver:
    def __init__(self, root: Any, source: Path | None, base_dir: Path | None, ref_root: Path | None, parse: Any):
        self.root = root
        self.source = source
        self.base_dir = base_dir
        self.ref_root = ref_root
        self.parse = parse
        self.documents: dict[Path, Any] = {}
        if source is not None:
            self.documents[source] = root

    # -- documents -----------------------------------------------------------

    def _document(self, path: Path) -> Any:
        if path not in self.documents:
            if self.ref_root is not None and not path.is_relative_to(self.ref_root):
                raise RefError(f"$ref to {path} is outside the allowed folder {self.ref_root}")
            try:
                text = path.read_text(encoding="utf-8")
            except FileNotFoundError as exc:
                raise RefError(f"$ref points at {path}, which does not exist") from exc
            except (OSError, UnicodeDecodeError) as exc:
                raise RefError(f"cannot read $ref target {path}: {exc}") from exc
            try:
                self.documents[path] = self.parse(text)
            except Exception as exc:
                raise RefError(f"$ref target {path} is not valid YAML/JSON: {exc}") from exc
        return self.documents[path]

    def _folder(self, current: Path | None) -> Path:
        if current is not None:
            return current.parent
        if self.base_dir is not None:
            return self.base_dir
        raise RefError(
            "a $ref to another file needs to know where the contract lives: load it from a file "
            "(contractsentinel lint/verify FILE), or pass base_dir"
        )

    # -- resolution ----------------------------------------------------------

    def resolve(self, node: Any, current: Path | None, document: Any, stack: tuple[str, ...]) -> Any:
        if isinstance(node, list):
            return [self.resolve(item, current, document, stack) for item in node]
        if not isinstance(node, dict):
            return node
        if REF_KEY not in node:
            return self._resolve_mapping(node, current, document, stack)
        ref = node[REF_KEY]
        if not isinstance(ref, str) or not ref:
            raise RefError(f"$ref must be a non-empty string, got {ref!r}")
        if "://" in ref:
            raise RefError(f"remote $ref {ref!r} is not supported; copy the file into your repository")
        if len(stack) >= MAX_DEPTH:
            raise RefError(f"$ref chain deeper than {MAX_DEPTH} levels at {ref!r}")

        file_part, _, fragment = ref.partition("#")
        if file_part:
            target_file = (self._folder(current) / unquote(file_part)).resolve()
            target_document = self._document(target_file)
        else:
            target_file, target_document = current, document
        where = f"{target_file.name if target_file else 'this file'}#{fragment}"
        if where in stack:
            chain = " -> ".join([*stack, where])
            raise RefError(f"circular $ref: {chain}")
        target = _pointer(target_document, fragment, ref)
        resolved = self.resolve(copy.deepcopy(target), target_file, target_document, (*stack, where))
        siblings = self._resolve_mapping({k: v for k, v in node.items() if k != REF_KEY}, current, document, stack)
        return _merge(resolved, siblings, ref)

    def _resolve_mapping(self, node: dict[str, Any], current: Path | None, document: Any, stack: tuple[str, ...]) -> Any:
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key in _LITERAL_KEYS:
                out[key] = value  # example values are data: a "$ref" inside them is just text
            elif key == "$fields" and isinstance(value, dict):
                # keys under $fields are literal field names ("$ref" may be a real JSON key there)
                out[key] = {name: self.resolve(spec, current, document, stack) for name, spec in value.items()}
            else:
                out[key] = self.resolve(value, current, document, stack)
        return out


def _pointer(document: Any, fragment: str, ref: str) -> Any:
    if fragment in ("", "/"):
        return document
    if not fragment.startswith("/"):
        raise RefError(f"$ref {ref!r}: the part after '#' must be a JSON pointer such as #/definitions/Product")
    node = document
    for raw in fragment[1:].split("/"):
        token = unquote(raw).replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and token in node:
            node = node[token]
        elif isinstance(node, list) and token.isdigit() and int(token) < len(node):
            node = node[int(token)]
        else:
            raise RefError(f"$ref {ref!r} points at nothing ('{token}' not found)")
    return node


def _merge(resolved: Any, siblings: dict[str, Any], ref: str) -> Any:
    if not siblings:
        return resolved
    if all(k.startswith("$") for k in siblings):
        if matchers.is_matcher(resolved):
            return {**resolved, **siblings}
        if isinstance(resolved, dict):
            return {"$fields": resolved, **siblings}
        if isinstance(resolved, list):
            raise RefError(f"cannot put {sorted(siblings)} next to $ref {ref!r}: it points at a list")
        return {"$equals": resolved, **siblings}
    if isinstance(resolved, dict) and not matchers.is_matcher(resolved):
        return {**resolved, **siblings}  # e.g. an interaction template with its own id/description
    raise RefError(f"keys {sorted(siblings)} next to $ref {ref!r} cannot be merged into what it points at")


def _default_parse(text: str) -> Any:
    import yaml

    if text.lstrip().startswith(("{", "[")):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
    return yaml.safe_load(text)
