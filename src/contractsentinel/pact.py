"""Pact v2/v3 import and export, so teams can switch in either direction.

:func:`import_pact` turns a Pact file into a ContractSentinel contract and lists every
matching rule it could not translate exactly. :func:`export_pact` writes a Pact file and
lists, path by path, what Pact cannot express (``$optional``, ``$nullable``, ``$oneOf``,
non-string ``$enum``, ``$format``, numeric and length bounds, ``$strict``): those parts
are exported as their example value, so the gap is shown honestly instead of hidden.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode

from . import __version__
from .contract import (
    Contract,
    ContractError,
    HttpRequest,
    HttpResponse,
    Interaction,
    MessageInteraction,
    ProviderState,
)
from .matchers import MISSING, example_of, inferred_type, is_matcher, is_optional, json_type

__all__ = ["PactError", "export_pact", "import_pact"]


class PactError(ContractError):
    """The input is not a usable Pact file, or the requested Pact version is not supported."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "interaction"


def _unique(base: str, used: set[str]) -> str:
    candidate, number = base, 2
    while candidate in used:
        candidate = f"{base}-{number}"
        number += 1
    used.add(candidate)
    return candidate


def _pact_child(path: str, key: str | int) -> str:
    if isinstance(key, int):
        return f"{path}[{key}]"
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_\-]*", key):
        return f"{path}.{key}"
    escaped = key.replace("'", "\\'")
    return f"{path}['{escaped}']"


_RULE_TOKEN = re.compile(r"\.(\*|[^.\[\]]+)|\[(\*|\d+)\]|\['((?:[^'\\]|\\.)*)'\]|\[\"((?:[^\"\\]|\\.)*)\"\]")


def _rule_tokens(path: str) -> list[str | int] | None:
    """Parse a Pact JSON path (``$.items[*].id``, ``$['a b']``) into tokens; ``*`` is a wildcard."""
    if not isinstance(path, str) or not path.startswith("$"):
        return None
    tokens: list[str | int] = []
    position = 1
    rest = path[1:]
    while position - 1 < len(rest):
        found = _RULE_TOKEN.match(rest, position - 1)
        if found is None:
            return None
        name, index, single, double = found.groups()
        if name is not None:
            tokens.append(name)
        elif index is not None:
            tokens.append("*" if index == "*" else int(index))
        else:
            tokens.append((single if single is not None else double).replace("\\'", "'").replace('\\"', '"'))
        position = found.end() + 1
    return tokens


def _token_matches(rule: str | int, node: str | int) -> bool:
    return rule == "*" or rule == node


_Entry = tuple[list[dict[str, Any]], str]  # matchers, combine


class _Rules:
    """Matching rules of one category (body, path, query, header, metadata) with Pact path lookup."""

    def __init__(self) -> None:
        self.by_path: dict[str, _Entry] = {}
        self._parsed: list[tuple[list[str | int], _Entry]] | None = None

    def add(self, path: str, entry: _Entry) -> None:
        self.by_path[path] = entry
        self._parsed = None

    def parsed(self) -> list[tuple[list[str | int], _Entry]]:
        if self._parsed is None:
            self._parsed = []
            for path, entry in self.by_path.items():
                tokens = _rule_tokens(path)
                if tokens is not None:
                    self._parsed.append((tokens, entry))
        return self._parsed

    def at(self, tokens: list[str | int]) -> _Entry | None:
        best: tuple[int, _Entry] | None = None
        for rule, entry in self.parsed():
            if len(rule) == len(tokens) and all(_token_matches(r, n) for r, n in zip(rule, tokens, strict=True)):
                weight = sum(1 for r in rule if r != "*")
                if best is None or weight >= best[0]:
                    best = (weight, entry)
        return best[1] if best else None

    def below(self, tokens: list[str | int]) -> bool:
        return any(
            len(rule) > len(tokens) and all(_token_matches(r, n) for r, n in zip(rule, tokens, strict=False))
            for rule, _ in self.parsed()
        )

    def unparseable(self) -> list[str]:
        return [p for p in self.by_path if _rule_tokens(p) is None]


def _entry(raw: Any) -> _Entry:
    if isinstance(raw, dict) and isinstance(raw.get("matchers"), list):
        return [m for m in raw["matchers"] if isinstance(m, dict)], str(raw.get("combine", "AND")).upper()
    if isinstance(raw, dict):
        return [raw], "AND"
    return [], "AND"


def _parse_rules(raw: Any, warnings: list[str], where: str) -> dict[str, _Rules]:
    """Normalise v2 (``$.body.x`` keys) and v3/v4 (``body``/``path``/``query``/``header`` categories) rules."""
    rules = {name: _Rules() for name in ("body", "path", "query", "header", "metadata")}
    if not isinstance(raw, dict):
        return rules
    categories = {"body": "body", "content": "body", "path": "path", "query": "query", "header": "header",
                  "headers": "header", "metadata": "metadata"}
    if any(key in categories for key in raw):
        for key, value in raw.items():
            category = categories.get(key)
            if category is None:
                warnings.append(f"{where}: unknown matching-rule category {key!r} ignored")
                continue
            if category == "path":
                rules["path"].add("$", _entry(value))
                continue
            if not isinstance(value, dict):
                continue
            for name, entry in value.items():
                if category == "body":
                    path = "$" + name[len("$.body"):] if name.startswith("$.body") else name
                    rules["body"].add(path, _entry(entry))
                else:
                    rules[category].add(name, _entry(entry))
        return rules
    for key, value in raw.items():
        if key == "$.body" or key.startswith(("$.body.", "$.body[")):
            rules["body"].add("$" + key[len("$.body"):], _entry(value))
        elif key == "$.path":
            rules["path"].add("$", _entry(value))
        elif key.startswith(("$.query.", "$.headers.", "$.header.")):
            category = "query" if key.startswith("$.query.") else "header"
            name = key.split(".", 2)[2]
            if name.startswith("[") and name.endswith("]"):
                name = name[1:-1].strip("'\"")
            rules[category].add(name, _entry(value))
        else:
            warnings.append(f"{where}: matching rule {key!r} not understood and ignored")
    return rules


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------


def _load(pact: dict[str, Any] | str | Path) -> dict[str, Any]:
    if isinstance(pact, dict):
        return pact
    if isinstance(pact, Path):
        try:
            text = pact.read_text(encoding="utf-8")
        except OSError as exc:
            raise PactError(f"cannot read Pact file {pact}: {exc.strerror or exc}") from exc
    elif isinstance(pact, str):
        text = pact
        stripped = pact.strip()
        if not stripped.startswith(("{", "[")) and "\n" not in stripped and len(stripped) < 4096:
            candidate = Path(stripped).expanduser()
            if not candidate.is_file():
                raise PactError(f"Pact file not found: {stripped}")
            return _load(candidate)
    else:
        raise PactError(f"cannot read a Pact file from a {type(pact).__name__}")
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise PactError(f"Pact file is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise PactError("a Pact file must be a JSON object")
    return data


def _spec_version(data: dict[str, Any]) -> str:
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    for key in ("pactSpecification", "pact-specification"):
        spec = metadata.get(key)
        if isinstance(spec, dict) and spec.get("version"):
            return str(spec["version"])
    if isinstance(metadata.get("pactSpecificationVersion"), str):
        return metadata["pactSpecificationVersion"]
    return "2.0.0"


def _major(version: str) -> int:
    found = re.match(r"\D*(\d+)", version)
    return int(found.group(1)) if found else 2


class _Importer:
    def __init__(self, major: int, warnings: list[str]) -> None:
        self.major = major
        self.warnings = warnings

    def warn(self, text: str) -> None:
        if text not in self.warnings:
            self.warnings.append(text)

    # -- values ----------------------------------------------------------------

    def convert(self, value: Any, tokens: list[str | int], rules: _Rules, inherited: bool, where: str) -> Any:
        own = rules.at(tokens)
        if own is not None and own[0]:
            matchers, combine = own
            specs = [self.apply(m, value, tokens, rules, where) for m in matchers]
            if len(specs) == 1:
                return specs[0]
            if combine == "OR":
                return {"$oneOf": [_as_matcher(s) for s in specs]}
            merged: dict[str, Any] = {}
            for spec in specs:
                if not is_matcher(spec):
                    return spec
                merged.update(spec)
            return merged
        if inherited:
            return self.typed(value, tokens, rules, where)
        if isinstance(value, dict):
            fields = {k: self.convert(v, [*tokens, k], rules, False, where) for k, v in value.items()}
            return _object_spec(fields)
        if isinstance(value, list):
            return [self.convert(v, [*tokens, i], rules, False, where) for i, v in enumerate(value)]
        return value

    def typed(self, value: Any, tokens: list[str | int], rules: _Rules, where: str) -> Any:
        """Pact's ``type`` matching, inherited from an ancestor."""
        if isinstance(value, dict):
            fields = {k: self.convert(v, [*tokens, k], rules, True, where) for k, v in value.items()}
            return _object_spec(fields)
        if isinstance(value, list):
            if not value:
                return {"$type": "array"}
            return {"$eachLike": self.convert(value[0], [*tokens, 0], rules, True, where)}
        if value is None:
            return None
        kind = json_type(value)
        return {"$type": "number" if kind in ("integer", "number") else kind, "$example": value}

    def apply(self, matcher: dict[str, Any], value: Any, tokens: list[str | int], rules: _Rules, where: str) -> Any:
        kind = matcher.get("match")
        if kind is None:
            kind = "regex" if "regex" in matcher else "type" if ("min" in matcher or "max" in matcher) else None
        path = "$" + "".join(f"[{t}]" if isinstance(t, int) else f".{t}" for t in tokens)
        problem = _matcher_problem(kind, matcher)
        if problem:
            self.warn(f"{where} {path}: {problem}; kept the example as a literal")
            return self.convert(value, tokens, _Rules(), False, where)
        if kind == "type":
            if isinstance(value, list):
                item = self.convert(value[0], [*tokens, 0], rules, True, where) if value else {"$type": "any"}
                spec: dict[str, Any] = {"$eachLike": item}
                if "min" in matcher or "max" in matcher:
                    spec["$minItems"] = int(matcher.get("min", 0))
                    if "max" in matcher:
                        spec["$maxItems"] = int(matcher["max"])
                elif not value:
                    spec["$minItems"] = 0
                return spec
            if isinstance(value, dict) and not rules.below(tokens):
                return {"$like": value}
            return self.typed(value, tokens, rules, where)
        if kind == "regex":
            if not isinstance(value, str):
                self.warn(f"{where} {path}: regex matcher on a non-string value; imported as a type match")
                return self.typed(value, tokens, rules, where)
            return {"$regex": str(matcher.get("regex", ".*")), "$example": value}
        if kind == "integer":
            return {"$type": "integer", "$example": value}
        if kind in ("decimal", "number"):
            return {"$type": "number", "$example": value}
        if kind == "boolean":
            return {"$type": "boolean", "$example": value}
        if kind == "include":
            return {"$regex": f"(?s).*{re.escape(str(matcher.get('value', '')))}.*", "$example": value}
        if kind == "equality":
            return self.convert(value, tokens, _Rules(), False, where)
        if kind == "null":
            return None
        if kind in ("date", "time", "timestamp", "datetime") and isinstance(value, str):
            pattern = matcher.get("format") or matcher.get(kind) or ""
            self.warn(
                f"{where} {path}: Pact {kind} matcher (format {pattern!r}) imported as 'any string'; "
                "add a $format or $regex to check it"
            )
            return {"$type": "string", "$example": value}
        self.warn(f"{where} {path}: Pact matcher {kind!r} has no ContractSentinel equivalent; kept the example as a literal")
        return self.convert(value, tokens, _Rules(), False, where)

    # -- interactions ----------------------------------------------------------

    def states(self, raw: dict[str, Any]) -> list[ProviderState]:
        states: list[ProviderState] = []
        if isinstance(raw.get("providerState"), str) and raw["providerState"]:
            states.append(ProviderState(raw["providerState"]))
        for state in raw.get("providerStates") or []:
            if isinstance(state, dict) and state.get("name"):
                states.append(ProviderState(str(state["name"]), dict(state.get("params") or {})))
            elif isinstance(state, str):
                states.append(ProviderState(state))
        return states

    def body(self, holder: dict[str, Any], key: str = "body") -> Any:
        if key not in holder:
            return MISSING
        value = holder[key]
        if self.major >= 4 and isinstance(value, dict) and "content" in value and (
            "contentType" in value or "encoded" in value
        ):
            if value.get("encoded"):
                self.warn("encoded (binary) Pact v4 bodies are kept as text")
            value = value.get("content")
        return value

    def interaction(self, raw: dict[str, Any], index: int, used: set[str]) -> Interaction:
        description = str(raw.get("description") or f"interaction {index + 1}")
        interaction_id = _unique(_slug(description), used)
        where = f"interaction {interaction_id!r}"
        request = raw.get("request") if isinstance(raw.get("request"), dict) else {}
        response = raw.get("response") if isinstance(raw.get("response"), dict) else {}
        req_rules = _parse_rules(request.get("matchingRules"), self.warnings, where)
        res_rules = _parse_rules(response.get("matchingRules"), self.warnings, where)
        for rules in (req_rules, res_rules):
            for bad in rules["body"].unparseable():
                    self.warn(f"{where}: matching rule path {bad!r} could not be parsed and was ignored")
        if request.get("generators") or response.get("generators"):
            self.warn(f"{where}: Pact generators are not imported (examples are used as they are)")
        raw_path = str(request.get("path") or "/")
        path: Any = raw_path
        path_rule = req_rules["path"].at([])
        if path_rule and path_rule[0]:
            converted = self.apply(path_rule[0][0], raw_path, [], _Rules(), f"{where} request.path")
            path = converted if is_matcher(converted) else raw_path
        query = self.query(request.get("query"), req_rules["query"], where)
        headers = self.headers(request.get("headers"), req_rules["header"], where)
        body = self.body(request)
        if body is not MISSING:
            body = self.convert(body, [], req_rules["body"], False, f"{where} request.body")
        res_body = self.body(response)
        if res_body is not MISSING:
            res_body = self.convert(res_body, [], res_rules["body"], False, f"{where} response.body")
        try:
            status = int(response.get("status", 200))
        except (TypeError, ValueError) as exc:
            raise PactError(f"{where}: response status must be a number") from exc
        return Interaction(
            id=interaction_id,
            description=description,
            request=HttpRequest(
                method=str(request.get("method") or "GET").upper(), path=path, query=query, headers=headers, body=body
            ),
            response=HttpResponse(
                status=status, headers=self.headers(response.get("headers"), res_rules["header"], where), body=res_body
            ),
            given=self.states(raw),
        )

    def query(self, raw: Any, rules: _Rules, where: str) -> dict[str, Any]:
        if isinstance(raw, str):
            parsed: dict[str, Any] = parse_qs(raw, keep_blank_values=True)
        elif isinstance(raw, dict):
            parsed = dict(raw)
        else:
            return {}
        out: dict[str, Any] = {}
        for name, values in parsed.items():
            values = values if isinstance(values, list) else [values]
            texts = [str(v) for v in values]
            spec: Any = texts[0] if len(texts) == 1 else texts
            entry = rules.by_path.get(name) or rules.by_path.get(f"$.{name}")
            if entry and entry[0]:
                if len(texts) == 1:
                    spec = self.apply(entry[0][0], texts[0], [name], _Rules(), f"{where} request.query")
                else:
                    self.warn(f"{where}: matcher on repeated query parameter {name!r} not imported; kept the literal values")
            out[str(name)] = spec
        return out

    def headers(self, raw: Any, rules: _Rules, where: str) -> dict[str, Any]:
        if not isinstance(raw, dict):
            return {}
        out: dict[str, Any] = {}
        lowered = {k.lower(): v for k, v in rules.by_path.items()}
        for name, value in raw.items():
            text = ", ".join(map(str, value)) if isinstance(value, list) else str(value)
            entry = lowered.get(str(name).lower())
            if entry and entry[0]:
                out[str(name)] = self.apply(entry[0][0], text, [str(name)], _Rules(), f"{where} headers")
            else:
                out[str(name)] = text
        return out

    def message(self, raw: dict[str, Any], index: int, used: set[str]) -> MessageInteraction:
        description = str(raw.get("description") or f"message {index + 1}")
        message_id = _unique(_slug(description), used)
        where = f"message {message_id!r}"
        rules = _parse_rules(raw.get("matchingRules"), self.warnings, where)
        if raw.get("generators"):
            self.warn(f"{where}: Pact generators are not imported (examples are used as they are)")
        contents = self.body(raw, "contents") if "contents" in raw else self.body(raw, "content")
        if isinstance(contents, dict) and self.major >= 4 and "content" in contents:
            contents = contents.get("content")
        payload = self.convert(None if contents is MISSING else contents, [], rules["body"], False, f"{where} payload")
        metadata_raw = dict(raw.get("metadata") or {}) if isinstance(raw.get("metadata"), dict) else {}
        channel = str(metadata_raw.pop("channel", "") or metadata_raw.get("destination") or metadata_raw.get("topic") or "")
        metadata: dict[str, Any] = {}
        for key, value in metadata_raw.items():
            entry = rules["metadata"].by_path.get(key)
            if entry and entry[0]:
                metadata[key] = self.apply(entry[0][0], value, [key], _Rules(), f"{where} metadata")
            else:
                metadata[key] = value
        return MessageInteraction(
            id=message_id, description=description, payload=payload, channel=channel, metadata=metadata,
            given=self.states(raw),
        )


def _count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _matcher_problem(kind: Any, matcher: dict[str, Any]) -> str | None:
    """Why a Pact matcher is unusable, or None. Malformed matchers become literals plus a warning."""
    if kind is not None and not isinstance(kind, str):
        return f"matcher type {kind!r} is not a string"
    for key in ("min", "max"):
        if key in matcher and not _count(matcher[key]):
            return f"'{key}' must be a non-negative integer, got {matcher[key]!r}"
    if kind == "regex":
        regex = matcher.get("regex")
        if not isinstance(regex, str):
            return "regex matcher without a regex string"
        try:
            re.compile(regex)
        except re.error as exc:
            return f"invalid regex {regex!r} ({exc})"
    if kind == "include" and not isinstance(matcher.get("value"), str):
        return "include matcher without a string value"
    return None


def _object_spec(fields: dict[str, Any]) -> dict[str, Any]:
    """A literal object spec; fields named like matcher keys (``$id``) go under ``$fields``."""
    if any(isinstance(k, str) and k.startswith("$") for k in fields):
        return {"$fields": fields}
    return fields


def _as_matcher(spec: Any) -> dict[str, Any]:
    if is_matcher(spec):
        return dict(spec)
    if isinstance(spec, dict):
        return {"$fields": spec}
    return {"$equals": spec}


def _guarded(where: str, build: Any, *args: Any) -> Any:
    """Run one interaction's import; anything unexpected becomes a :class:`PactError` naming it."""
    try:
        return build(*args)
    except (PactError, ContractError):
        raise
    except Exception as exc:
        raise PactError(f"{where}: cannot import ({type(exc).__name__}: {str(exc)[:160]})") from exc


def import_pact(pact: dict[str, Any] | str | Path) -> tuple[Contract, list[str]]:
    """Import a Pact v2/v3 file (path, JSON text or dict). Returns the contract and warnings.

    Matching rules map to matchers: ``type`` -> ``$like``/``$type`` (with ``min``/``max`` on
    arrays -> ``$eachLike`` + ``$minItems``/``$maxItems``), ``regex`` and ``include`` ->
    ``$regex``, ``integer``/``decimal``/``number``/``boolean`` -> ``$type``, ``equality`` ->
    literal. Anything else becomes a literal and a warning. Pact v4 is read on a best-effort basis.
    """
    data = _load(pact)
    version = _spec_version(data)
    major = _major(version)
    warnings: list[str] = []
    consumer = data.get("consumer", {}).get("name") if isinstance(data.get("consumer"), dict) else None
    provider = data.get("provider", {}).get("name") if isinstance(data.get("provider"), dict) else None
    if not consumer or not provider:
        raise PactError("Pact file needs consumer.name and provider.name")
    if major >= 4:
        warnings.append(f"Pact specification {version} is imported on a best-effort basis (HTTP and message interactions)")
    importer = _Importer(major, warnings)
    used: set[str] = set()
    interactions: list[Interaction] = []
    messages: list[MessageInteraction] = []
    for key in ("interactions", "messages"):
        if data.get(key) is not None and not isinstance(data[key], list):
            raise PactError(f"'{key}' must be a list, got {type(data[key]).__name__}")
    for index, raw in enumerate(data.get("interactions") or []):
        if not isinstance(raw, dict):
            raise PactError(f"interactions[{index}] must be an object")
        kind = str(raw.get("type") or "")
        if "message" in kind.lower():
            if kind.lower().startswith("synchronous"):
                warnings.append(f"interactions[{index}]: synchronous messages are imported as a one-way message (request part only)")
                raw = {**raw, "contents": (raw.get("request") or {}).get("contents")}
            messages.append(_guarded(f"interactions[{index}]", importer.message, raw, index, used))
        else:
            interactions.append(_guarded(f"interactions[{index}]", importer.interaction, raw, index, used))
    for index, raw in enumerate(data.get("messages") or []):
        if not isinstance(raw, dict):
            raise PactError(f"messages[{index}] must be an object")
        messages.append(_guarded(f"messages[{index}]", importer.message, raw, index, used))
    contract = Contract(
        consumer=str(consumer),
        provider=str(provider),
        interactions=interactions,
        messages=messages,
        metadata={"imported_from": "pact", "pact_specification": version},
    )
    return Contract.from_dict(contract.to_dict()), warnings


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


def _export_major(spec_version: Any) -> int:
    found = re.fullmatch(r"\s*v?(\d+)(?:\.\d+)*\s*", str(spec_version))
    major = int(found.group(1)) if found else None
    if major not in (2, 3):
        raise PactError(f"unsupported Pact specification version {spec_version!r}; use 2.0.0 or 3.0.0")
    return major


class _Exporter:
    def __init__(self, major: int, warnings: list[str], where: str) -> None:
        self.major = major
        self.warnings = warnings
        self.where = where
        self.rules: dict[str, list[dict[str, Any]]] = {}

    def warn(self, path: str, text: str) -> None:
        message = f"{self.where} {path}: {text}"
        if message not in self.warnings:
            self.warnings.append(message)

    def rule(self, path: str, matcher: dict[str, Any]) -> None:
        existing = self.rules.setdefault(path, [])
        if matcher not in existing:
            existing.append(matcher)

    def export(self, spec: Any, path: str, cascade: bool = False) -> Any:
        if is_matcher(spec):
            return self.matcher(spec, path, cascade)
        if isinstance(spec, dict):
            out: dict[str, Any] = {}
            for key, sub in spec.items():
                child = _pact_child(path, key)
                if is_optional(sub) and "$example" not in sub:
                    self.warn(child, "optional field omitted from the example (Pact cannot express optional fields)")
                    continue
                value = self.export(sub, child, cascade)
                if value is not MISSING:
                    out[key] = value
            return out
        if isinstance(spec, list):
            return [self.export(sub, f"{path}[{i}]", cascade) for i, sub in enumerate(spec)]
        if cascade:
            self.literal_under_type(path)
        return spec

    def literal_under_type(self, path: str) -> None:
        if self.major >= 3:
            self.rule(path, {"match": "equality"})
        else:
            self.warn(path, "exact value inside a type-matched array; Pact v2 only checks its type")

    def matcher(self, spec: dict[str, Any], path: str, cascade: bool) -> Any:
        if spec.get("$optional"):
            self.warn(path, "$optional cannot be expressed in Pact; exported as a required field")
        if spec.get("$nullable"):
            self.warn(path, "$nullable cannot be expressed in Pact; a null value will fail Pact verification")
        if "$equals" in spec:
            if cascade:
                self.literal_under_type(path)
            return spec["$equals"]
        if "$oneOf" in spec and isinstance(spec["$oneOf"], list) and spec["$oneOf"]:
            self.warn(path, f"$oneOf with {len(spec['$oneOf'])} shapes cannot be expressed in Pact; exported the first shape only")
            return self.export(spec["$oneOf"][0], path, cascade)
        if "$like" in spec:
            return self.like(spec["$like"], path)
        if "$eachLike" in spec:
            min_items = int(spec.get("$minItems", 1))
            rule: dict[str, Any] = {"match": "type", "min": min_items}
            if "$maxItems" in spec:
                rule["max"] = int(spec["$maxItems"])
            self.rule(path, rule)
            item = self.export(spec["$eachLike"], f"{path}[*]", True)
            return [item for _ in range(max(1, min_items))]
        if isinstance(spec.get("$fields"), dict):
            if spec.get("$strict"):
                self.warn(path, "$strict cannot be expressed in Pact; extra fields will be allowed")
            return self.export(spec["$fields"], path, cascade)
        for key, label in (("$min", "numeric bounds"), ("$max", "numeric bounds"),
                           ("$minLength", "length bounds"), ("$maxLength", "length bounds")):
            if key in spec:
                self.warn(path, f"{label} ({key}) cannot be expressed in Pact; only the type is checked")
        example = example_of(spec)
        if isinstance(spec.get("$enum"), list):
            values = [v for v in spec["$enum"] if v is not None]
            if values and all(isinstance(v, str) for v in values) and "$regex" not in spec:
                self.rule(path, {"match": "regex", "regex": "^(?:" + "|".join(re.escape(v) for v in values) + ")$"})
                self.warn(path, f"$enum {json.dumps(values)} has no Pact equivalent; exported as a regex alternative")
            else:
                self.rule(path, {"match": "type"})
                self.warn(path, f"$enum {json.dumps(values)} cannot be expressed in Pact; only the type is checked")
            return example
        if "$regex" in spec:
            self.rule(path, {"match": "regex", "regex": spec["$regex"]})
            return example
        if "$format" in spec:
            self.warn(path, f"$format {spec['$format']} has no Pact equivalent; only the type is checked")
        kind = inferred_type(spec)
        if kind == "null" or example is None:
            return example
        if kind == "integer":
            if self.major >= 3:
                self.rule(path, {"match": "integer"})
            else:
                self.rule(path, {"match": "type"})
                self.warn(path, "Pact v2 cannot tell integers from decimals; exported as a type match")
        elif kind == "number":
            self.rule(path, {"match": "number"} if self.major >= 3 else {"match": "type"})
        else:
            if kind == "any":
                self.warn(path, "$type any cannot be expressed in Pact; exported as a type match on the example")
            self.rule(path, {"match": "type"})
        return example

    def like(self, template: Any, path: str) -> Any:
        if is_matcher(template):
            return self.matcher(template, path, True)
        if isinstance(template, list):
            self.rule(path, {"match": "type", "min": 1} if template else {"match": "type"})
            return [self.like_child(template[0], f"{path}[*]")] if template else []
        self.rule(path, {"match": "type"})
        if isinstance(template, dict):
            return {k: self.like_child(v, _pact_child(path, k)) for k, v in template.items()}
        return template

    def like_child(self, template: Any, path: str) -> Any:
        if is_matcher(template):
            return self.matcher(template, path, True)
        if isinstance(template, dict):
            return {k: self.like_child(v, _pact_child(path, k)) for k, v in template.items()}
        if isinstance(template, list):
            if template:
                self.rule(path, {"match": "type", "min": 1})
                return [self.like_child(template[0], f"{path}[*]")]
            return []
        return template

    def simple(self, spec: Any, path: str) -> Any:
        """Query values and headers: only regex (and plain types) translate."""
        if not is_matcher(spec):
            return spec
        example = example_of(spec)
        if "$regex" in spec:
            self.rule(path, {"match": "regex", "regex": spec["$regex"]})
        elif isinstance(spec.get("$enum"), list) and all(isinstance(v, str) for v in spec["$enum"]):
            self.rule(path, {"match": "regex", "regex": "^(?:" + "|".join(re.escape(v) for v in spec["$enum"]) + ")$"})
        elif "$equals" not in spec:
            self.rule(path, {"match": "type"})
            if set(spec) - {"$type", "$example", "$description", "$optional"}:
                self.warn(path, "only the type of this value is checked by Pact")
        if spec.get("$optional"):
            self.warn(path, "$optional cannot be expressed in Pact; exported as always sent")
        return example


def _rules_v2(prefix: str, rules: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for path, matchers in rules.items():
        merged: dict[str, Any] = {}
        for matcher in matchers:
            merged.update(matcher)
        out[prefix + path[1:] if path.startswith("$") else f"{prefix}.{path}"] = merged
    return out


def _rules_v3(rules: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    return {path: {"matchers": matchers, "combine": "AND"} for path, matchers in rules.items()}


def _states(given: list[ProviderState], major: int, warnings: list[str], where: str) -> dict[str, Any]:
    if not given:
        return {}
    if major >= 3:
        return {"providerStates": [{"name": s.name, **({"params": s.params} if s.params else {})} for s in given]}
    if len(given) > 1 or given[0].params:
        warnings.append(f"{where}: Pact v2 supports one provider state without parameters; exported only {given[0].name!r}")
    return {"providerState": given[0].name}


def _export_interaction(interaction: Interaction, major: int, warnings: list[str]) -> dict[str, Any]:
    where = f"interaction '{interaction.id}'"
    req, res = interaction.request, interaction.response
    request: dict[str, Any] = {"method": req.method, "path": req.example_path}
    response: dict[str, Any] = {"status": res.status}
    path_rules = _Exporter(major, warnings, f"{where} request.path")
    if is_matcher(req.path):
        if "$regex" in req.path:
            path_rules.rule("$", {"match": "regex", "regex": req.path["$regex"]})
        elif "$equals" not in req.path:
            path_rules.warn("$", "path matcher without $regex cannot be expressed; exported the example path")
    query_rules = _Exporter(major, warnings, f"{where} request.query")
    if req.query:
        values = {name: query_rules.simple(spec, name) for name, spec in req.query.items()}
        if major >= 3:
            request["query"] = {k: [str(x) for x in v] if isinstance(v, list) else [str(v)] for k, v in values.items()}
        else:
            request["query"] = urlencode({k: [str(x) for x in v] if isinstance(v, list) else str(v) for k, v in values.items()}, doseq=True)
    req_header_rules = _Exporter(major, warnings, f"{where} request.headers")
    if req.headers:
        request["headers"] = {name: str(req_header_rules.simple(spec, name)) for name, spec in req.headers.items()}
    req_body = _Exporter(major, warnings, f"{where} request.body")
    if req.body is not MISSING:
        request["body"] = req_body.export(req.body, "$")
    res_header_rules = _Exporter(major, warnings, f"{where} response.headers")
    if res.headers:
        response["headers"] = {name: str(res_header_rules.simple(spec, name)) for name, spec in res.headers.items()}
    res_body = _Exporter(major, warnings, f"{where} response.body")
    if res.body is not MISSING:
        response["body"] = res_body.export(res.body, "$")
    if major >= 3:
        request_rules: dict[str, Any] = {}
        if path_rules.rules:
            request_rules["path"] = {"matchers": path_rules.rules["$"], "combine": "AND"}
        if query_rules.rules:
            request_rules["query"] = _rules_v3(query_rules.rules)
        if req_header_rules.rules:
            request_rules["header"] = _rules_v3(req_header_rules.rules)
        if req_body.rules:
            request_rules["body"] = _rules_v3(req_body.rules)
        response_rules: dict[str, Any] = {}
        if res_header_rules.rules:
            response_rules["header"] = _rules_v3(res_header_rules.rules)
        if res_body.rules:
            response_rules["body"] = _rules_v3(res_body.rules)
    else:
        request_rules = {**_rules_v2("$.path", path_rules.rules), **_rules_v2("$.query", query_rules.rules),
                         **_rules_v2("$.headers", req_header_rules.rules), **_rules_v2("$.body", req_body.rules)}
        response_rules = {**_rules_v2("$.headers", res_header_rules.rules), **_rules_v2("$.body", res_body.rules)}
    if request_rules:
        request["matchingRules"] = request_rules
    if response_rules:
        response["matchingRules"] = response_rules
    if interaction.strict:
        warnings.append(f"{where}: strict matching cannot be expressed in Pact; extra response fields will be allowed")
    return {
        "description": interaction.description,
        **_states(interaction.given, major, warnings, where),
        "request": request,
        "response": response,
    }


def _export_message(message: MessageInteraction, warnings: list[str]) -> dict[str, Any]:
    where = f"message '{message.id}'"
    payload = _Exporter(3, warnings, f"{where} payload")
    contents = payload.export(message.payload, "$")
    meta = _Exporter(3, warnings, f"{where} metadata")
    metadata = {key: meta.simple(spec, key) for key, spec in message.metadata.items()}
    if message.channel:
        metadata.setdefault("channel", message.channel)
    out: dict[str, Any] = {"description": message.description, **_states(message.given, 3, warnings, where)}
    out["contents"] = None if contents is MISSING else contents
    out["metadata"] = metadata
    rules: dict[str, Any] = {}
    if payload.rules:
        rules["body"] = _rules_v3(payload.rules)
    if meta.rules:
        rules["metadata"] = _rules_v3(meta.rules)
    if rules:
        out["matchingRules"] = rules
    return out


def export_pact(contract: Contract, *, spec_version: str = "3.0.0") -> tuple[dict[str, Any], list[str]]:
    """Export a contract as a Pact v2 or v3 document. Returns the Pact dict and warnings.

    Each warning names a path whose rule Pact cannot express; that part is exported as
    its example value (or a type match), so the Pact is weaker than the contract there.
    """
    major = _export_major(spec_version)
    warnings: list[str] = []
    pact: dict[str, Any] = {
        "consumer": {"name": contract.consumer},
        "provider": {"name": contract.provider},
        "interactions": [_export_interaction(i, major, warnings) for i in contract.interactions],
        "metadata": {
            "pactSpecification": {"version": "3.0.0" if major >= 3 else "2.0.0"},
            "contractsentinel": {"version": __version__},
        },
    }
    if contract.messages:
        ids = ", ".join(m.id for m in contract.messages)
        if major < 3:
            warnings.append(f"Pact v2 has no message interactions; not exported: {ids}")
        else:
            pact["messages"] = [_export_message(m, warnings) for m in contract.messages]
            warnings.append(
                "Pact v3 normally keeps messages in a separate message pact; this file has both 'interactions' and "
                f"'messages' ({ids}); split it if your Pact tooling expects that"
            )
    return pact, warnings
