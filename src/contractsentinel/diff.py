"""OpenAPI breaking-change diff with consumer impact analysis.

:func:`diff_specs` compares two versions of a provider's OpenAPI document and classifies
every change as ``breaking`` or ``non-breaking``. :func:`analyse` then maps each breaking
change to the consumer interactions it actually affects, so the report says *which
consumer interaction breaks because of which change*, even for consumers that never
published a contract to a broker (pass their contract files).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import matchers
from .contract import Contract, Interaction
from .matchers import MISSING, child_path, is_matcher, is_optional, walk_fields
from .openapi import (
    OpenAPI,
    Operation,
    _accepts,
    _closed,
    _is_json_media,
    _normalise_template,
    _pick_media,
    _Resolver,
    _schema_values,
    _types,
    _view,
)
from .reports import JUnitCase, junit_xml

__all__ = ["Change", "DiffReport", "Impact", "analyse", "diff_specs"]

Source = OpenAPI | dict[str, Any] | str | Path


@dataclass
class Change:
    """One difference between two OpenAPI versions.

    ``location`` is ``operation``, ``request.query`` / ``request.header`` / ``request.path`` /
    ``request.cookie`` (with the parameter name in ``field``), ``request.body``,
    ``response.<status>`` or ``response.<status>.body``. ``field`` is the JSON path inside
    the body (``$.price``, ``$.items[*].id``), or ``""`` for operation-level changes.
    """

    severity: str
    category: str
    method: str
    path: str
    location: str
    field: str
    message: str
    detail: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    @property
    def breaking(self) -> bool:
        """True for a breaking change."""
        return self.severity == "breaking"

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "category": self.category,
            "method": self.method,
            "path": self.path,
            "location": self.location,
            "field": self.field,
            "message": self.message,
        }

    def __str__(self) -> str:
        return f"{self.severity.upper()} {self.method} {self.path} [{self.location}] {self.field}: {self.message}"


@dataclass
class Impact:
    """A breaking change and the consumer interactions it affects (``consumer``, ``interaction_id``, ``field``)."""

    change: Change
    affected: list[dict[str, str]]

    def to_dict(self) -> dict[str, Any]:
        return {"change": self.change.to_dict(), "affected": [dict(a) for a in self.affected]}


@dataclass
class DiffReport:
    """Changes between two OpenAPI versions plus their impact on known consumers.

    With contracts, ``ok`` means no breaking change affects any of them. Without contracts
    (``contracts_checked is None``) the impact is unknown, so ``ok`` means no breaking change
    at all: the report fails closed.
    """

    changes: list[Change]
    impacts: list[Impact]
    contracts_checked: int | None = None

    @property
    def breaking(self) -> list[Change]:
        """Every breaking change."""
        return [c for c in self.changes if c.breaking]

    @property
    def non_breaking(self) -> list[Change]:
        """Every non-breaking change."""
        return [c for c in self.changes if not c.breaking]

    @property
    def blocking(self) -> list[Impact]:
        """Breaking changes that affect at least one consumer interaction."""
        return [i for i in self.impacts if i.affected and i.change.breaking]

    @property
    def ok(self) -> bool:
        """No blocking change (or, without contracts, no breaking change at all)."""
        if self.contracts_checked is None:
            return not self.breaking
        return not self.blocking

    @property
    def affected_consumers(self) -> list[str]:
        """Names of the consumers a blocking change affects."""
        return sorted({a["consumer"] for i in self.blocking for a in i.affected})

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "breaking": len(self.breaking),
            "non_breaking": len(self.non_breaking),
            "contracts_checked": self.contracts_checked,
            "affected_consumers": self.affected_consumers,
            "changes": [c.to_dict() for c in self.changes],
            "impacts": [i.to_dict() for i in self.impacts],
            "blocking": [i.to_dict() for i in self.blocking],
        }

    def _headline(self) -> str:
        verdict = "OK" if self.ok else "BLOCKED"
        text = f"OpenAPI diff: {verdict}: {len(self.breaking)} breaking, {len(self.non_breaking)} non-breaking change(s)"
        if self.contracts_checked is None:
            return text + " (no consumer contracts given, so every breaking change counts)"
        consumers = ", ".join(self.affected_consumers) or "none"
        return text + f"; {self.contracts_checked} contract(s) checked, affected consumers: {consumers}"

    def to_text(self) -> str:
        lines = [self._headline()]
        if self.breaking:
            lines.append("Breaking changes:")
            lines += [f"  - {c.method} {c.path} [{c.location}] {c.message}" for c in self.breaking]
        if self.non_breaking:
            lines.append("Non-breaking changes:")
            lines += [f"  - {c.method} {c.path} [{c.location}] {c.message}" for c in self.non_breaking]
        if self.contracts_checked is not None:
            if self.blocking:
                lines.append("Consumer impact:")
                for impact in self.blocking:
                    for hit in impact.affected:
                        where = f" (field {hit['field']})" if hit.get("field") else ""
                        lines.append(
                            f"  BLOCKING {hit['consumer']} / {hit['interaction_id']}{where}: {impact.change.message}"
                        )
            else:
                lines.append("Consumer impact: no consumer interaction is affected.")
        return "\n".join(lines)

    def to_markdown(self) -> str:
        lines = [f"### {self._headline()}", ""]
        if self.changes:
            lines += ["| Severity | Operation | Location | Field | Change |", "|---|---|---|---|---|"]
            for c in self.changes:
                lines.append(
                    f"| {c.severity} | `{c.method} {c.path}` | {c.location} | `{c.field}` | {_md(c.message)} |"
                )
        else:
            lines.append("No changes.")
        if self.blocking:
            lines += ["", "#### Consumer impact", "", "| Consumer | Interaction | Field | Breaking change |", "|---|---|---|---|"]
            for impact in self.blocking:
                for hit in impact.affected:
                    lines.append(
                        f"| {hit['consumer']} | `{hit['interaction_id']}` | `{hit.get('field', '')}` | "
                        f"{_md(impact.change.message)} |"
                    )
        return "\n".join(lines) + "\n"

    def to_junit_xml(self) -> str:
        cases = []
        for change in self.breaking:
            hits = next((i.affected for i in self.impacts if i.change is change), [])
            failing = self.contracts_checked is None or bool(hits)
            text = "\n".join(f"{h['consumer']} / {h['interaction_id']} {h.get('field', '')}" for h in hits)
            cases.append(
                JUnitCase(
                    name=f"{change.method} {change.path} {change.location} {change.field}".strip(),
                    classname=f"diff.{change.category}",
                    failure_message=change.message if failing else None,
                    failure_text=text,
                )
            )
        return junit_xml("OpenAPI diff", cases)


def _md(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _fmt(values: Any) -> str:
    return json.dumps(values, default=str)


def _kinds(types: set[str] | None) -> set[str]:
    return {"any"} if not types else set(types)


def _covers(readers: set[str], values: set[str]) -> bool:
    """Every value type in ``values`` can be handled by some reader type."""
    return all(any(_accepts(r, v) for r in readers) for v in values)


class _Differ:
    def __init__(self, old: OpenAPI, new: OpenAPI) -> None:
        self.old, self.new = old, new
        self.ra, self.rb = old._resolver(), new._resolver()
        self.changes: list[Change] = []

    def emit(self, severity: str, category: str, op: Operation, location: str, field_path: str, message: str, **detail: Any) -> None:
        self.changes.append(
            Change(severity, category, op.method, op.path_template, location, field_path, message, detail)
        )

    # -- operations ----------------------------------------------------------

    def run(self) -> list[Change]:
        old_ops = {(op.method, _normalise_template(op.path_template)): op for op in self.old.operations()}
        new_ops = {(op.method, _normalise_template(op.path_template)): op for op in self.new.operations()}
        new_paths = {_normalise_template(str(p)) for p in (self.new.spec.get("paths") or {})}
        for key, op in old_ops.items():
            if key in new_ops:
                self._operation(op, new_ops[key])
            elif key[1] not in new_paths:
                self.emit("breaking", "path-removed", op, "operation", "", f"path {op.path_template} was removed ({op.method})")
            else:
                self.emit("breaking", "operation-removed", op, "operation", "", f"operation {op.label} was removed")
        for key, op in new_ops.items():
            if key not in old_ops:
                self.emit("non-breaking", "operation-added", op, "operation", "", f"operation {op.label} was added")
        return self.changes

    def _operation(self, a: Operation, b: Operation) -> None:
        try:
            self._parameters(a, b)
            self._request_body(a, b)
            self._responses(a, b)
        except Exception as exc:  # fail closed: an operation we could not compare counts as breaking
            self.emit("breaking", "comparison-failed", b, "operation", "",
                      f"could not compare {b.label} ({type(exc).__name__}: {str(exc)[:160]}); treat it as breaking")

    @staticmethod
    def _param_key(op: Operation, param: dict[str, Any]) -> tuple[str, str]:
        location = str(param.get("in"))
        name = str(param.get("name"))
        if location == "path":  # path parameters may be renamed: match them by position
            names = re.findall(r"\{([^}/]+)\}", op.path_template)
            return location, f"#{names.index(name)}" if name in names else name
        if location == "header":
            return location, name.lower()
        return location, name

    def _parameters(self, a: Operation, b: Operation) -> None:
        old = {self._param_key(a, p): p for p in a.parameters}
        new = {self._param_key(b, p): p for p in b.parameters}
        for key, param in new.items():
            location, name = key[0], str(param.get("name"))
            where = f"request.{location}"
            before = old.get(key)
            required = bool(param.get("required")) or location == "path"
            if before is None:
                if required:
                    self.emit("breaking", "parameter-required-added", b, where, name,
                              f"new required {location} parameter '{name}' on {b.label}")
                else:
                    self.emit("non-breaking", "parameter-added", b, where, name,
                              f"new optional {location} parameter '{name}' on {b.label}")
                continue
            if required and not (bool(before.get("required")) or location == "path"):
                self.emit("breaking", "parameter-became-required", b, where, name,
                          f"{location} parameter '{name}' on {b.label} became required")
            self._parameter_schema(b, where, name, before, param)
        for key, param in old.items():
            if key not in new:
                name = str(param.get("name"))
                self.emit("non-breaking", "parameter-removed", b, f"request.{key[0]}", name,
                          f"{key[0]} parameter '{name}' was removed from {b.label}")

    def _parameter_schema(self, op: Operation, where: str, name: str, before: dict[str, Any], after: dict[str, Any]) -> None:
        sa = self.ra.resolve(self.old._convert(before.get("schema") or {}))
        sb = self.rb.resolve(self.new._convert(after.get("schema") or {}))
        ta, tb = _kinds(_types(sa)) - {"null"}, _kinds(_types(sb)) - {"null"}
        if "string" in tb:
            tb = tb | {"integer", "number", "boolean"}  # parameters travel as text: a string accepts them all
        if ta != tb and not _covers(tb, ta):
            self.emit("breaking", "parameter-type-changed", op, where, name,
                      f"parameter '{name}' on {op.label} changed type from {'/'.join(sorted(ta))} to {'/'.join(sorted(tb))}",
                      new_types=sorted(tb))
            return
        for keyword, before, after, tighter in _constraint_changes(sa, sb):
            text = _describe_constraint(keyword, before, after)
            if tighter:
                self.emit("breaking", "parameter-constraint-tightened", op, where, name,
                          f"parameter '{name}' on {op.label}: {text}; values that were valid can now be rejected",
                          keyword=keyword, before=before, after=after)
            else:
                self.emit("non-breaking", "parameter-constraint-loosened", op, where, name,
                          f"parameter '{name}' on {op.label}: {text}")
        ea, eb = _schema_values(sa), _schema_values(sb)
        if eb is not None:
            removed = [v for v in (ea or []) if v not in eb]
            if ea is None:
                self.emit("breaking", "parameter-enum-added", op, where, name,
                          f"parameter '{name}' on {op.label} now only accepts {_fmt(eb)}", values=eb, allowed=eb)
            elif removed:
                self.emit("breaking", "parameter-enum-value-removed", op, where, name,
                          f"parameter '{name}' on {op.label} no longer accepts {_fmt(removed)}", values=removed, allowed=eb)

    # -- request body ----------------------------------------------------------

    def _request_body(self, a: Operation, b: Operation) -> None:
        old_body, new_body = a.request_body, b.request_body
        if new_body is None:
            if old_body is not None:
                self.emit("non-breaking", "request-body-removed", b, "request.body", "", f"{b.label} no longer documents a request body")
            return
        if old_body is None:
            severity = "breaking" if new_body.get("required") else "non-breaking"
            self.emit(severity, "request-body-added", b, "request.body", "",
                      f"{b.label} now {'requires' if new_body.get('required') else 'accepts'} a request body",
                      required=bool(new_body.get("required")))
            return
        if new_body.get("required") and not old_body.get("required"):
            self.emit("breaking", "request-body-became-required", b, "request.body", "", f"{b.label} now requires a request body",
                      required=True)
        old_media = _pick_media(old_body.get("content"), "application/json")
        new_media = _pick_media(new_body.get("content"), "application/json")
        if old_media is None or not _is_json_media(old_media[0]):
            return
        if new_media is None or not _is_json_media(new_media[0]):
            self.emit("breaking", "request-media-type-removed", b, "request.body", "",
                      f"{b.label} no longer accepts {old_media[0]} request bodies")
            return
        sa = old_media[1].get("schema") if isinstance(old_media[1], dict) else None
        sb = new_media[1].get("schema") if isinstance(new_media[1], dict) else None
        if isinstance(sa, dict) and isinstance(sb, dict):
            self._schema(b, "request.body", "request", self.old._convert(sa), self.new._convert(sb), "$", set(), 0)

    # -- responses ---------------------------------------------------------------

    def _responses(self, a: Operation, b: Operation) -> None:
        for status, old_response in a.responses.items():
            where = f"response.{status}"
            new_response = b.responses.get(status)
            if new_response is None:
                success = status.startswith("2")
                self.emit("breaking" if success else "non-breaking", "response-removed", b, where, "",
                          f"response {status} of {b.label} was removed", status=status)
                continue
            old_media = _pick_media(old_response.get("content"), "application/json")
            if old_media is None or not _is_json_media(old_media[0]):
                continue
            new_media = _pick_media(new_response.get("content"), "application/json")
            if new_media is None or not _is_json_media(new_media[0]):
                self.emit("breaking", "response-media-type-removed", b, where, "",
                          f"response {status} of {b.label} no longer returns {old_media[0]}", status=status)
                continue
            sa = old_media[1].get("schema") if isinstance(old_media[1], dict) else None
            sb = new_media[1].get("schema") if isinstance(new_media[1], dict) else None
            if isinstance(sa, dict) and isinstance(sb, dict):
                self._schema(b, f"{where}.body", "response", self.old._convert(sa), self.new._convert(sb), "$", set(), 0)
        for status in b.responses:
            if status not in a.responses:
                self.emit("non-breaking", "response-added", b, f"response.{status}", "",
                          f"response {status} was added to {b.label}", status=status)

    # -- schemas -----------------------------------------------------------------

    def _schema(self, op: Operation, where: str, direction: str, sa: Any, sb: Any, path: str,
                seen: set[tuple[str, str]], depth: int) -> None:
        if depth > 40:
            return
        if isinstance(sa, dict) and isinstance(sb, dict) and "$ref" in sa and "$ref" in sb:
            key = (json.dumps(sa, sort_keys=True, default=str), json.dumps(sb, sort_keys=True, default=str))
            if key in seen:
                return  # recursive schema: this pair is already being compared
            seen = seen | {key}
        ra, null_a = self.ra.split_null(self.ra.resolve(sa))
        rb, null_b = self.rb.split_null(self.rb.resolve(sb))
        response = direction == "response"
        prefix = f"{op.label} {where.replace('.body', ' body').replace('response.', 'response ')}"
        here = path if path != "$" else "the body"

        if response and null_b and not null_a:
            self.emit("breaking", "response-became-nullable", op, where, path, f"{prefix}: {here} may now be null")
        elif not response and null_a and not null_b:
            self.emit("breaking", "request-no-longer-nullable", op, where, path, f"{prefix}: {here} no longer accepts null")
        elif null_a != null_b:
            self.emit("non-breaking", "nullable-changed", op, where, path,
                      f"{prefix}: {here} {'may now be null' if null_b else 'is no longer nullable'}")

        if self._variants(op, where, direction, ra, rb, path, seen, depth, prefix, here):
            return

        ta, tb = _kinds(_types(ra)) - {"null"}, _kinds(_types(rb)) - {"null"}
        if ta and tb and ta != tb:
            ok = _covers(ta, tb) if response else _covers(tb, ta)
            names = f"from {'/'.join(sorted(ta))} to {'/'.join(sorted(tb))}"
            if not ok:
                self.emit("breaking", f"{direction}-type-changed", op, where, path, f"{prefix}: {here} changed type {names}",
                          new_types=sorted(tb))
                return
            self.emit("non-breaking", f"{direction}-type-changed", op, where, path,
                      f"{prefix}: {here} changed type {names} (compatible)")

        self._enum(op, where, direction, ra, rb, path, prefix, here)
        self._constraints(op, where, direction, ra, rb, path, prefix, here)

        props_a = ra.get("properties") if isinstance(ra.get("properties"), dict) else {}
        props_b = rb.get("properties") if isinstance(rb.get("properties"), dict) else {}
        if props_a or props_b:
            self._properties(op, where, direction, ra, rb, props_a, props_b, path, seen, depth, prefix)
        if not response and not _closed(ra) and _closed(rb):
            self.emit("breaking", "request-additional-properties-restricted", op, where, path,
                      f"{prefix}: {here} no longer accepts undocumented fields (additionalProperties: false)",
                      allowed=sorted(props_b))
        items_a, items_b = ra.get("items"), rb.get("items")
        if isinstance(items_a, dict) and isinstance(items_b, dict):
            self._schema(op, where, direction, items_a, items_b, f"{path}[*]", seen, depth + 1)

    def _constraints(self, op: Operation, where: str, direction: str, ra: dict[str, Any], rb: dict[str, Any],
                     path: str, prefix: str, here: str) -> None:
        """Length, range, item-count, pattern, format and multipleOf changes.

        A request rule that gets stricter breaks clients that send values the old rule allowed.
        A response rule that gets looser can break consumers that rely on the old rule
        (a 50-character column, a positive-only number); impact analysis checks each
        consumer's own matchers to see whether it really does.
        """
        for keyword, before, after, tighter in _constraint_changes(ra, rb):
            text = _describe_constraint(keyword, before, after)
            detail = {"keyword": keyword, "before": before, "after": after}
            if direction == "response":
                if tighter:
                    self.emit("non-breaking", "response-constraint-tightened", op, where, path,
                              f"{prefix}: {here} {text} (stricter output)", **detail)
                else:
                    self.emit("breaking", "response-constraint-loosened", op, where, path,
                              f"{prefix}: {here} {text}; values outside the old rule can now appear", **detail)
            elif tighter:
                self.emit("breaking", "request-constraint-tightened", op, where, path,
                          f"{prefix}: {here} {text}; requests that were valid can now be rejected", **detail)
            else:
                self.emit("non-breaking", "request-constraint-loosened", op, where, path, f"{prefix}: {here} {text}", **detail)

    def _enum(self, op: Operation, where: str, direction: str, ra: dict[str, Any], rb: dict[str, Any], path: str,
              prefix: str, here: str) -> None:
        ea = _schema_values(ra)
        eb = _schema_values(rb)
        ea = None if ea is None else [v for v in ea if v is not None]
        eb = None if eb is None else [v for v in eb if v is not None]
        if ea is None and eb is None:
            return
        added = [v for v in (eb or []) if ea is not None and v not in ea]
        removed = [v for v in (ea or []) if eb is not None and v not in eb]
        if direction == "response":
            if added:
                self.emit("breaking", "response-enum-value-added", op, where, path,
                          f"{prefix}: {here} may now be {_fmt(added)} (was one of {_fmt(ea)})", values=added)
            if ea is not None and eb is None:
                self.emit("breaking", "response-enum-removed", op, where, path,
                          f"{prefix}: {here} is no longer restricted to {_fmt(ea)}", values=ea)
            if removed:
                self.emit("non-breaking", "response-enum-value-removed", op, where, path,
                          f"{prefix}: {here} is never {_fmt(removed)} any more")
            if ea is None and eb is not None:
                self.emit("non-breaking", "response-enum-added", op, where, path, f"{prefix}: {here} is now restricted to {_fmt(eb)}")
        else:
            if removed:
                self.emit("breaking", "request-enum-value-removed", op, where, path,
                          f"{prefix}: {here} no longer accepts {_fmt(removed)} (accepts {_fmt(eb)})", values=removed, allowed=eb)
            if ea is None and eb is not None:
                self.emit("breaking", "request-enum-added", op, where, path,
                          f"{prefix}: {here} now only accepts {_fmt(eb)}", values=None, allowed=eb)
            if added:
                self.emit("non-breaking", "request-enum-value-added", op, where, path, f"{prefix}: {here} now also accepts {_fmt(added)}")
            if ea is not None and eb is None:
                self.emit("non-breaking", "request-enum-removed", op, where, path, f"{prefix}: {here} accepts any value now")

    def _properties(self, op: Operation, where: str, direction: str, ra: dict[str, Any], rb: dict[str, Any],
                    props_a: dict[str, Any], props_b: dict[str, Any], path: str, seen: set[tuple[str, str]],
                    depth: int, prefix: str) -> None:
        req_a = {r for r in ra.get("required") or [] if isinstance(r, str)}
        req_b = {r for r in rb.get("required") or [] if isinstance(r, str)}
        response = direction == "response"

        def read_only(resolver: _Resolver, schema: Any) -> bool:
            flag = "readOnly" if not response else "writeOnly"
            return bool(resolver.resolve(schema).get(flag))

        for name, sub_a in props_a.items():
            sub = child_path(path, name)
            if name not in props_b:
                if response:
                    self.emit("breaking", "response-property-removed", op, where, sub, f"{prefix}: property '{name}' ({sub}) was removed")
                elif _closed(rb):
                    self.emit("breaking", "request-property-removed", op, where, sub,
                              f"{prefix}: property '{name}' ({sub}) was removed and undocumented fields are rejected")
                else:
                    self.emit("non-breaking", "request-property-removed", op, where, sub, f"{prefix}: property '{name}' ({sub}) was removed")
                continue
            if response and name in req_a and name not in req_b:
                self.emit("breaking", "response-property-optional", op, where, sub,
                          f"{prefix}: property '{name}' ({sub}) is no longer required, so it may be missing")
            if not response and name in req_b and name not in req_a and not read_only(self.rb, props_b[name]):
                self.emit("breaking", "request-property-became-required", op, where, sub,
                          f"{prefix}: property '{name}' ({sub}) is now required")
            self._schema(op, where, direction, sub_a, props_b[name], sub, seen, depth + 1)
        for name, sub_b in props_b.items():
            if name in props_a:
                continue
            sub = child_path(path, name)
            if not response and name in req_b and not read_only(self.rb, sub_b):
                self.emit("breaking", "request-property-required-added", op, where, sub,
                          f"{prefix}: new required property '{name}' ({sub})")
            else:
                self.emit("non-breaking", f"{direction}-property-added", op, where, sub, f"{prefix}: new optional property '{name}' ({sub})"
                          if not response or name not in req_b else f"{prefix}: new property '{name}' ({sub})")

    def _variants(self, op: Operation, where: str, direction: str, ra: dict[str, Any], rb: dict[str, Any], path: str,
                  seen: set[tuple[str, str]], depth: int, prefix: str, here: str) -> bool:
        key_a = "oneOf" if isinstance(ra.get("oneOf"), list) else "anyOf" if isinstance(ra.get("anyOf"), list) else None
        key_b = "oneOf" if isinstance(rb.get("oneOf"), list) else "anyOf" if isinstance(rb.get("anyOf"), list) else None
        if key_a is None and key_b is None:
            return False
        names_a = self._variant_names(ra.get(key_a) if key_a else [])
        names_b = self._variant_names(rb.get(key_b) if key_b else [])
        added = [n for n in names_b if n not in names_a]
        removed = [n for n in names_a if n not in names_b]
        response = direction == "response"
        if added:
            self.emit("breaking" if response else "non-breaking", f"{direction}-variant-added", op, where, path,
                      f"{prefix}: {here} has new variant(s) {added}")
        if removed:
            self.emit("non-breaking" if response else "breaking", f"{direction}-variant-removed", op, where, path,
                      f"{prefix}: {here} lost variant(s) {removed}")
        for name, variant_a in names_a.items():
            if name in names_b:
                self._schema(op, where, direction, variant_a, names_b[name], path, seen, depth + 1)
        return True

    def _variant_names(self, variants: Any) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for index, variant in enumerate(variants or []):
            if isinstance(variant, dict) and isinstance(variant.get("$ref"), str):
                out[variant["$ref"].rsplit("/", 1)[-1]] = variant
            else:
                title = variant.get("title") if isinstance(variant, dict) else None
                out[str(title or f"variant {index + 1}")] = variant
        return out


# -- constraints ---------------------------------------------------------------

_UPPER_BOUNDS = ("maxLength", "maximum", "exclusiveMaximum", "maxItems", "maxProperties")
_LOWER_BOUNDS = ("minLength", "minimum", "exclusiveMinimum", "minItems", "minProperties")
_TEXT_RULES = ("pattern", "format")
_CONSTRAINT_NAMES = {
    "maxLength": "maximum length",
    "minLength": "minimum length",
    "maximum": "maximum",
    "minimum": "minimum",
    "exclusiveMaximum": "exclusive maximum",
    "exclusiveMinimum": "exclusive minimum",
    "maxItems": "maximum number of items",
    "minItems": "minimum number of items",
    "maxProperties": "maximum number of properties",
    "minProperties": "minimum number of properties",
    "pattern": "pattern",
    "format": "format",
    "multipleOf": "multipleOf",
    "uniqueItems": "unique items",
}


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _constraint_changes(ra: Any, rb: Any) -> list[tuple[str, Any, Any, bool]]:
    """(keyword, before, after, tighter) for every validation keyword that changed.

    ``tighter`` is True when the new rule accepts fewer values. Pattern and format
    changes count as tighter: there is no way to prove a new regex accepts everything
    the old one did.
    """
    if not isinstance(ra, dict) or not isinstance(rb, dict):
        return []
    changes = []
    for keyword in (*_UPPER_BOUNDS, *_LOWER_BOUNDS, *_TEXT_RULES, "multipleOf", "uniqueItems"):
        before, after = ra.get(keyword), rb.get(keyword)
        if before == after:
            continue
        if keyword in _UPPER_BOUNDS or keyword in _LOWER_BOUNDS or keyword == "multipleOf":
            if (before is not None and not _number(before)) or (after is not None and not _number(after)):
                continue  # malformed value: nothing reliable to compare
            if after is None:
                tighter = False
            elif before is None:
                tighter = True
            elif keyword in _UPPER_BOUNDS:
                tighter = after < before
            elif keyword in _LOWER_BOUNDS:
                tighter = after > before
            else:  # multipleOf: looser only when the new step divides the old one
                tighter = not (after and float(before / after).is_integer())
        elif keyword in _TEXT_RULES:
            if (before is not None and not isinstance(before, str)) or (after is not None and not isinstance(after, str)):
                continue
            tighter = after is not None
        else:  # uniqueItems
            tighter = bool(after) and not bool(before)
            if bool(after) == bool(before):
                continue
        changes.append((keyword, before, after, tighter))
    return changes


def _describe_constraint(keyword: str, before: Any, after: Any) -> str:
    name = _CONSTRAINT_NAMES.get(keyword, keyword)
    if keyword == "uniqueItems":
        return "now requires unique items" if after else "no longer requires unique items"
    show = (lambda v: f"/{v}/") if keyword == "pattern" else (lambda v: f"{v}")
    if before is None:
        return f"{name} {show(after)} added"
    if after is None:
        return f"{name} {show(before)} removed"
    return f"{name} changed from {show(before)} to {show(after)}"


_OWN_BOUND = {
    "maxLength": "$maxLength",
    "minLength": "$minLength",
    "maximum": "$max",
    "exclusiveMaximum": "$max",
    "minimum": "$min",
    "exclusiveMinimum": "$min",
    "maxItems": "$maxItems",
    "minItems": "$minItems",
    "pattern": "$regex",
    "format": "$format",
}


def _value_satisfies(value: Any, keyword: str, bound: Any) -> bool:
    """Whether one concrete value passes the new JSON Schema rule (values of another type pass)."""
    numeric = ("maximum", "exclusiveMaximum", "minimum", "exclusiveMinimum", "multipleOf")
    if keyword in numeric and isinstance(value, str):
        try:  # query and header parameters travel as text
            value = float(value)
        except ValueError:
            return True
    try:
        if keyword in ("maxLength", "minLength") and isinstance(value, str):
            return len(value) <= bound if keyword == "maxLength" else len(value) >= bound
        if keyword in ("maxItems", "minItems") and isinstance(value, list):
            return len(value) <= bound if keyword == "maxItems" else len(value) >= bound
        if _number(value):
            if keyword == "maximum":
                return value <= bound
            if keyword == "exclusiveMaximum":
                return value < bound
            if keyword == "minimum":
                return value >= bound
            if keyword == "exclusiveMinimum":
                return value > bound
            if keyword == "multipleOf":
                return float(value / bound).is_integer()
        if keyword == "pattern" and isinstance(value, str):
            return re.search(bound, value) is not None  # JSON Schema patterns are not anchored
        if keyword == "format" and isinstance(value, str) and bound in matchers.FORMATS:
            return matchers.check_format(bound, value)
        if keyword == "uniqueItems" and isinstance(value, list):
            return len({json.dumps(v, sort_keys=True, default=str) for v in value}) == len(value)
    except (re.error, TypeError, ZeroDivisionError):
        return False
    return True


def _known_values(spec: Any) -> list[Any] | None:
    """The exact values a spec allows, when it pins them (a literal, $equals or $enum)."""
    if not matchers.is_matcher(spec):
        return None if isinstance(spec, (dict, list)) else [spec]
    if "$equals" in spec:
        return [spec["$equals"]]
    if isinstance(spec.get("$enum"), list):
        return list(spec["$enum"])
    return None


def _guaranteed(spec: Any, keyword: str, bound: Any) -> bool:
    """True when everything the consumer sends under ``spec`` already passes the new request rule."""
    if bound is None:
        return True
    values = _known_values(spec)
    if values is not None:
        return all(_value_satisfies(v, keyword, bound) for v in values)
    if not matchers.is_matcher(spec):
        return False
    own = spec.get(_OWN_BOUND.get(keyword, ""), None)
    if own is None:
        return False
    if keyword in ("maxLength", "maximum", "maxItems"):
        return _number(own) and own <= bound
    if keyword == "exclusiveMaximum":
        return _number(own) and own < bound
    if keyword in ("minLength", "minimum", "minItems"):
        return _number(own) and own >= bound
    if keyword == "exclusiveMinimum":
        return _number(own) and own > bound
    return own == bound  # pattern / format: only the very same rule is a guarantee


def _relies_on(spec: Any, keyword: str, after: Any) -> bool:
    """True when a consumer's response matcher would reject values the looser provider rule now allows."""
    if not matchers.is_matcher(spec):
        return False
    own = spec.get(_OWN_BOUND.get(keyword, ""), None)
    if own is None:
        return False
    if keyword in ("maxLength", "maxItems", "maximum", "exclusiveMaximum"):
        return after is None or (_number(after) and after > own)
    if keyword in ("minLength", "minItems", "minimum", "exclusiveMinimum"):
        return after is None or (_number(after) and after < own)
    return own != after  # pattern / format


def diff_specs(old: Source, new: Source) -> list[Change]:
    """Compare two OpenAPI versions and classify every change as breaking or non-breaking.

    Breaking: a removed path/operation, a removed 2xx response, a new required parameter;
    in responses, a removed or no-longer-required property, an incompatible type change, new
    enum values, becoming nullable, a new oneOf/anyOf variant; in requests, a new required
    property, an incompatible type change (integer -> number widening is fine), removed enum
    values, no longer nullable, ``additionalProperties`` changed to false. Array items are
    compared recursively. Everything else is non-breaking.
    """
    return _Differ(OpenAPI.from_source(old), OpenAPI.from_source(new)).run()


# ---------------------------------------------------------------------------
# Consumer impact
# ---------------------------------------------------------------------------

_TOKEN = re.compile(r'\.[^.\[]+|\[\*\]|\[\d+\]|\["(?:[^"\\]|\\.)*"\]')


def _parent(path: str) -> str | None:
    tokens = _TOKEN.findall(path[1:]) if path.startswith("$") else []
    if not tokens:
        return None
    return "$" + "".join(tokens[:-1])


def _ancestors(path: str) -> list[str]:
    out = []
    current = _parent(path)
    while current is not None:
        out.append(current)
        current = _parent(current)
    return out


def _opaque(spec: Any) -> bool:
    """A spec that accepts a whole subtree without listing its fields (``{$type: object}``, ``{$type: any}``)."""
    if isinstance(spec, (dict, list)) and not is_matcher(spec):
        return False
    if is_matcher(spec):
        if "$fields" in spec or "$eachLike" in spec or "$oneOf" in spec:
            return False
        if "$like" in spec and isinstance(spec["$like"], (dict, list)):
            return False
    return True


def _find_field(fields: dict[str, Any], target: str) -> str | None:
    """The consumer field that ``target`` touches: itself, a descendant, or an opaque ancestor."""
    if target in fields:
        return target
    for path in fields:
        if path.startswith((target + ".", target + "[")):
            return target
    for ancestor in _ancestors(target):
        if ancestor in fields:
            return ancestor if _opaque(fields[ancestor]) else None
    return None


def _status_matches(key: str, status: int) -> bool:
    key = key.upper()
    if key == "DEFAULT":
        return True
    if key.endswith("XX"):
        return key[0] == str(status)[0]
    return key == str(status)


class _ImpactFinder:
    def __init__(self, old: OpenAPI, new: OpenAPI) -> None:
        self.old, self.new = old, new

    def on_operation(self, change: Change, interaction: Interaction) -> bool:
        if interaction.request.method.upper() != change.method:
            return False
        target = _normalise_template(change.path)
        for api in (self.new, self.old):
            op = api.find_operation(change.method, interaction.request.example_path)
            if op is not None and _normalise_template(op.path_template) == target:
                return True
        return False

    def affects(self, change: Change, interaction: Interaction) -> str | None:
        """The field (or ``""`` for the whole interaction) through which ``change`` breaks ``interaction``."""
        location = change.location
        if location == "operation":
            return ""
        if location.startswith("response."):
            status_key = location.split(".")[1]
            if not _status_matches(status_key, interaction.response.status):
                return None
            if not location.endswith(".body"):
                return "" if (change.category == "response-removed" or interaction.response.body is not MISSING) else None
            return self._body_field(change, interaction.response.body)
        if location == "request.body":
            return self._request_body(change, interaction)
        return self._parameter(change, interaction)

    def _parameter(self, change: Change, interaction: Interaction) -> str | None:
        location = change.location.split(".", 1)[1]
        name = change.field
        if location == "query":
            sent = name in interaction.request.query
            value = interaction.request.example_query().get(name)
        elif location == "header":
            matches = [k for k in interaction.request.headers if str(k).lower() == name.lower()]
            sent = bool(matches)
            value = interaction.request.example_headers().get(matches[0]) if matches else None
        else:  # path and cookie parameters: every call on the operation is affected
            return name
        if change.category in ("parameter-required-added", "parameter-became-required"):
            return None if sent else name
        if not sent:
            return None
        if change.category == "parameter-constraint-tightened":
            keyword, bound = change.detail.get("keyword", ""), change.detail.get("after")
            specs = [v for k, v in (interaction.request.query.items() if location == "query" else interaction.request.headers.items())
                     if str(k).lower() == name.lower()]
            spec = specs[0] if specs else None
            if spec is not None and _guaranteed(spec, keyword, bound):
                return None
            return name
        allowed = change.detail.get("allowed")
        if allowed is not None and value is not None:
            values = value if isinstance(value, list) else [value]
            texts = {str(v) for v in allowed}
            return name if any(str(v) not in texts for v in values) else None
        return name

    def _request_body(self, change: Change, interaction: Interaction) -> str | None:
        body = interaction.request.body
        category = change.category
        if category in ("request-body-added", "request-body-became-required"):
            return "$" if body is MISSING else None
        if body is MISSING:
            return None
        if category == "request-media-type-removed":
            return "$"
        fields = dict(walk_fields(body))
        target = change.field
        if category in ("request-property-required-added", "request-property-became-required"):
            parent = _parent(target) or "$"
            parent_sent = parent in fields or parent == "$"
            spec = fields.get(target, MISSING)
            if parent_sent and (spec is MISSING or is_optional(spec)):
                return target
            return None
        if category == "request-property-removed":
            return target if target in fields else None
        if category == "request-additional-properties-restricted":
            allowed = set(change.detail.get("allowed") or [])
            for path in fields:
                if _parent(path) == target and path != target:
                    name = path[len(target):].lstrip(".")
                    if name.startswith('["'):
                        name = json.loads(name[1:-1])
                    if name not in allowed and not path.endswith("[*]"):
                        return path
            return None
        hit = _find_field(fields, target)
        if hit is None:
            return None
        spec = fields.get(hit)
        if category == "request-constraint-tightened":
            if hit != target:
                return None  # the consumer only sends an opaque parent; nothing tells us it uses this field
            return None if _guaranteed(spec, change.detail.get("keyword", ""), change.detail.get("after")) else hit
        view = _view(spec)
        if category == "request-no-longer-nullable":
            return hit if view.accepts_null and view.kind != "any" else None
        if category in ("request-enum-value-removed", "request-enum-added"):
            sent_values = view.values()
            if sent_values is None:
                return hit
            allowed = change.detail.get("allowed") or []
            return hit if any(v not in allowed for v in sent_values if v is not None) else None
        if category == "request-type-changed":
            new_types = set(change.detail.get("new_types") or [])
            if view.kind not in (None, "any") and new_types and any(_accepts(t, view.kind) for t in new_types):
                return None
            return hit
        return hit

    def _body_field(self, change: Change, body: Any) -> str | None:
        if body is MISSING:
            return None
        fields = dict(walk_fields(body))
        hit = _find_field(fields, change.field)
        if hit is None:
            return None
        spec = fields.get(hit)
        view = _view(spec)
        category = change.category
        refinement = (
            "response-property-optional",
            "response-became-nullable",
            "response-enum-value-added",
            "response-enum-removed",
            "response-type-changed",
            "response-constraint-loosened",
        )
        if category in refinement and hit != change.field:
            return None  # an opaque ancestor ({$type: object}) still matches whatever changed inside it
        if category == "response-constraint-loosened":
            return hit if _relies_on(spec, change.detail.get("keyword", ""), change.detail.get("after")) else None
        if category == "response-property-optional":
            return None if is_optional(spec) else hit
        if category == "response-became-nullable":
            return None if view.accepts_null else hit
        if category == "response-enum-value-added":
            accepted = view.values()
            if accepted is None:
                return None  # the consumer accepts any value of the type
            return hit if any(v not in accepted for v in change.detail.get("values") or []) else None
        if category == "response-enum-removed":
            return hit if view.values() is not None else None
        if category == "response-type-changed":
            new_types = set(change.detail.get("new_types") or [])
            if view.kind and new_types and all(_accepts(view.kind, t) for t in new_types):
                return None
            return hit
        return hit


def analyse(old: Source, new: Source, contracts: list[Contract] | None = None) -> DiffReport:
    """Diff two OpenAPI versions and map every breaking change to the consumer interactions it breaks.

    A change affects an interaction when the method and path template match the interaction's
    request and, for field-level changes, the field (or a descendant, or an ancestor the consumer
    reads as a whole) appears in the interaction's body spec. Where it matters the consumer's
    own spec is consulted: a field the consumer already marks ``$optional`` is not broken when
    the provider stops requiring it, and a new enum value only breaks consumers that restrict
    that field with ``$enum``. Without ``contracts`` the report has no impacts and fails closed.
    """
    a, b = OpenAPI.from_source(old), OpenAPI.from_source(new)
    changes = _Differ(a, b).run()
    if contracts is None:
        return DiffReport(changes=changes, impacts=[], contracts_checked=None)
    finder = _ImpactFinder(a, b)
    impacts: list[Impact] = []
    for change in changes:
        if not change.breaking:
            continue
        affected: list[dict[str, str]] = []
        for contract in contracts:
            for interaction in contract.interactions:
                if not finder.on_operation(change, interaction):
                    continue
                hit = finder.affects(change, interaction)
                if hit is not None:
                    affected.append(
                        {
                            "consumer": contract.consumer,
                            "provider": contract.provider,
                            "interaction_id": interaction.id,
                            "field": hit,
                        }
                    )
        impacts.append(Impact(change=change, affected=affected))
    return DiffReport(changes=changes, impacts=impacts, contracts_checked=len(contracts))
