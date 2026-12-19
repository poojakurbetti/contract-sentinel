"""MCP server: ContractSentinel's checks as tools for AI assistants.

Start it with ``contractsentinel mcp`` (stdio). Claude Desktop, Claude Code, Cursor
and any other MCP client can then lint contracts, verify providers, check OpenAPI
compatibility and drift, diff OpenAPI versions, ask can-i-deploy and convert Pact
files.

Inputs are content strings, so an assistant can pass the text of a file it has
open. Each tool also takes optional ``*_path`` arguments; these are read only when
they resolve inside ``CONTRACTSENTINEL_ROOT`` (default: the current directory), so a
client cannot make the server read arbitrary files.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

__all__ = ["INSTRUCTIONS", "MATCHERS_REFERENCE", "create_server", "main"]

INSTRUCTIONS = """\
ContractSentinel is a contract testing kit. A consumer describes what it needs from a provider
in a YAML/JSON contract (format: resource contractsentinel://matchers). Typical workflow:
1. lint_contract on a contract you write or edit.
2. check_openapi_compatibility to compare it with the provider's OpenAPI document.
3. verify_provider against a running provider (base_url, plus state_url for provider states).
4. diff_openapi to see which consumers an API change would break.
5. can_i_deploy before releasing a version to an environment.
Pass file contents as text, or *_path arguments for files inside the project folder.
When a check fails, use the review_contract_failure prompt with the JSON result."""

MATCHERS_REFERENCE = """\
ContractSentinel contract format (contractsentinel: 1)

contractsentinel: 1
consumer: web-shop
provider: product-service
interactions:
  - id: get-product                 # unique id
    description: fetch one product
    given:                          # provider states (set up through the state hook)
      - state: product exists
        params: {id: 10}
    request:
      method: GET
      path: {$regex: "^/products/[0-9]+$", $example: /products/10}   # or a literal "/products/10"
      query: {category: lighting}  # values are strings or matchers
      headers: {Accept: application/json}
      body: ...                     # optional spec
    response:
      status: 200
      headers: {Content-Type: application/json}
      body:
        id: {$type: integer, $example: 10}
        discount: {$type: number, $optional: true, $nullable: true}
    strict: false                   # optional: fail on fields the contract does not list
messages:
  - id: product-price-changed
    channel: product.price.changed
    payload: {productId: {$type: integer, $example: 10}}
    metadata: {contentType: application/json}

A spec is a literal (matched exactly), a plain object (each field is a spec; extra fields
are allowed unless strict), a list (matched position by position) or a matcher: a mapping
whose keys all start with "$".

Matcher keys
  $type        string | integer | number | boolean | object | array | null | any
  $example     example value, used by the mock and by the verifier's requests
  $regex       full-match regular expression (strings); add an $example
  $enum        list of allowed values
  $format      uuid | date-time | date | time | email | uri | ipv4 | ipv6
  $min $max    inclusive numeric bounds
  $minLength $maxLength   string length bounds
  $optional    the field may be absent from its parent object
  $nullable    the value may be null
  $eachLike    every array item matches this spec ($minItems defaults to 1)
  $minItems $maxItems     array length bounds
  $oneOf       list of specs; the value matches at least one
  $like        example value matched by type, recursively
  $fields      object spec, when the object itself needs $optional / $nullable / $strict
  $strict      object: fail on fields the spec does not list
  $equals      exact value (when a literal would look like a matcher)
  $description free text, ignored by matching

Tips
  - List only the fields the consumer reads; the provider stays free to change the rest.
  - Use $optional for fields that may be absent and $nullable for fields that may be null.
  - Keep $enum lists to the values the consumer can handle; a new provider value then shows
    up as a breaking change before it reaches production.
"""


# ---------------------------------------------------------------------------
# Input helpers
# ---------------------------------------------------------------------------


def _root() -> Path:
    return Path(os.environ.get("CONTRACTSENTINEL_ROOT") or os.getcwd()).resolve()


def _resolve_inside_root(path: str, what: str) -> Path:
    root = _root()
    candidate = (root / path).resolve()
    if not candidate.is_relative_to(root):
        raise ToolError(f"{what}: {path!r} is outside the allowed folder {root} (set CONTRACTSENTINEL_ROOT to change it)")
    return candidate


def _read_inside_root(path: str, what: str) -> str:
    candidate = _resolve_inside_root(path, what)
    if not candidate.is_file():
        raise ToolError(f"{what}: no such file {path!r} in {_root()}")
    try:
        return candidate.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ToolError(f"{what}: cannot read {path!r}: {exc}") from exc


def _text(content: str | None, path: str | None, what: str) -> str:
    if content and content.strip():
        return content
    if path:
        return _read_inside_root(path, what)
    raise ToolError(f"pass the {what} as text, or a {what.replace(' ', '_')}_path inside {_root()}")


def _contract(content: str | None, path: str | None, what: str = "contract") -> Any:
    from .contract import Contract, ContractError

    try:
        return Contract.loads(_text(content, path, what), base_dir=_root(), ref_root=_root())
    except ContractError as exc:
        raise ToolError(f"{what} is not a valid ContractSentinel contract: {exc}") from exc


def _spec(content: str | None, path: str | None, what: str = "openapi") -> dict[str, Any]:
    from .openapi import load_spec

    try:
        if not (content and content.strip()) and path:
            # from a file: references to other files are bundled, but only from inside the root
            return load_spec(_resolve_inside_root(path, what), ref_root=_root())
        return load_spec(_text(content, path, what))
    except ToolError:
        raise
    except Exception as exc:  # parse and validation problems are input errors
        raise ToolError(f"{what} is not a usable OpenAPI 3 document: {exc}") from exc


def _json(content: str | None, path: str | None, what: str) -> Any:
    text = _text(content, path, what)
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ToolError(f"{what} is not valid JSON: {exc}") from exc


def _url(value: str, what: str) -> str:
    if not value.startswith(("http://", "https://")):
        raise ToolError(f"{what} must start with http:// or https:// (got {value!r})")
    return value


def _broker(target: str | None) -> Any:
    from .broker import open_broker

    if target and target.startswith(("http://", "https://")):
        return open_broker(target)
    if target:
        path = _resolve_inside_root(target, "broker")
    else:
        configured = os.environ.get("CONTRACTSENTINEL_BROKER") or ".contractsentinel/broker.db"
        if configured.startswith(("http://", "https://")):
            return open_broker(configured)
        path = (_root() / configured).resolve()
    if not path.is_file():
        raise ToolError(f"no broker database at {path}; publish something first or pass broker=<URL or file>")
    return open_broker(str(path))


# ---------------------------------------------------------------------------
# Prompt helper
# ---------------------------------------------------------------------------


def _failure_digest(data: Any, limit: int = 40) -> list[str]:
    """Pull the failing parts out of any ContractSentinel report dict."""
    lines: list[str] = []
    if not isinstance(data, dict):
        return lines
    for result in data.get("results") or []:
        if isinstance(result, dict) and not result.get("passed", True):
            lines.append(f"- interaction {result.get('interaction_id')} ({result.get('kind', 'http')}) failed")
            if result.get("error"):
                lines.append(f"    error: {result['error']}")
            for m in result.get("mismatches") or []:
                lines.append(
                    f"    {m.get('path')}: {m.get('message')} (expected {m.get('expected')}, got {m.get('actual')}, "
                    f"rule {m.get('rule')})"
                )
    for finding in data.get("findings") or []:
        if isinstance(finding, dict):
            where = finding.get("interaction_id") or f"{finding.get('method', '')} {finding.get('path', '')}".strip()
            lines.append(
                f"- {finding.get('severity', 'error')}: {where} {finding.get('location', '')}: {finding.get('message')}"
            )
    for impact in data.get("blocking") or data.get("impacts") or []:
        if isinstance(impact, dict):
            change = impact.get("change") or {}
            who = ", ".join(f"{a.get('consumer')}/{a.get('interaction_id')}" for a in impact.get("affected") or [])
            lines.append(
                f"- {change.get('method')} {change.get('path')} {change.get('field')}: {change.get('message')} → {who}"
            )
    for row in data.get("rows") or []:
        if isinstance(row, dict) and not row.get("ok", True):
            lines.append(
                f"- {row.get('consumer')} {row.get('consumer_version')} → {row.get('provider')} "
                f"{row.get('provider_version')}: {row.get('reason')}"
            )
    for problem in data.get("problems") or []:
        lines.append(f"- {problem}")
    if len(lines) > limit:
        lines = [*lines[:limit], f"- … and {len(lines) - limit} more"]
    return lines


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


def create_server() -> MCPServer:
    """Build the ContractSentinel MCP server (tools, the matcher reference resource and a review prompt)."""
    server = MCPServer("contractsentinel", instructions=INSTRUCTIONS)

    @server.tool()
    def lint_contract(contract: str = "", contract_path: str | None = None) -> dict[str, Any]:
        """Check a ContractSentinel contract (YAML or JSON text) for problems.

        Checks YAML syntax, the contract JSON Schema (typos such as `methd` get a "did you mean"
        hint) and semantics (bad regexes, examples that break their own rules). Returns ok, the
        consumer/provider names, interaction and message ids, provider states and every problem.
        """
        from .contract import Contract, ContractError, lint_text

        text = _text(contract, contract_path, "contract")
        problems = lint_text(text, base_dir=_root(), ref_root=_root())
        result: dict[str, Any] = {"ok": not problems, "problems": problems}
        try:
            parsed = Contract.loads(text, base_dir=_root(), ref_root=_root())
        except ContractError as exc:
            result["error"] = str(exc)
            return result
        result.update(
            consumer=parsed.consumer,
            provider=parsed.provider,
            interactions=[i.id for i in parsed.interactions],
            messages=[m.id for m in parsed.messages],
            provider_states=parsed.provider_states,
        )
        return result

    @server.tool()
    def verify_provider(
        contract: str = "",
        base_url: str = "",
        state_url: str | None = None,
        strict: bool = False,
        message_url: str | None = None,
        headers: dict[str, str] | None = None,
        contract_path: str | None = None,
    ) -> dict[str, Any]:
        """Verify a running provider against a contract.

        Sends each interaction's request to base_url, sets up provider states through state_url
        (POST {action, state, params}) and fetches messages from message_url. Returns the full
        verification report: passed, a summary and, per interaction, mismatches with JSON path,
        expected and actual values. "preflight" lists setup problems found before anything ran.
        """
        from .verifier import ProviderVerifier

        parsed = _contract(contract, contract_path)
        verifier = ProviderVerifier(
            _url(base_url, "base_url"),
            state_url=_url(state_url, "state_url") if state_url else None,
            message_url=_url(message_url, "message_url") if message_url else None,
            strict=strict,
            extra_headers=headers or None,
        )
        preflight = verifier.preflight(parsed)
        report = verifier.verify(parsed)
        return {**report.to_dict(), "passed": report.passed, "preflight": preflight}

    @server.tool()
    def check_openapi_compatibility(
        contract: str = "",
        openapi: str = "",
        contract_path: str | None = None,
        openapi_path: str | None = None,
    ) -> dict[str, Any]:
        """Check a consumer contract against the provider's OpenAPI 3 document (bi-directional).

        Errors mean the provider, as documented, can break the consumer: undocumented fields,
        fields the provider may omit, type or enum differences, nullability, unknown operations.
        """
        from .openapi import check_compatibility

        report = check_compatibility(_contract(contract, contract_path), _spec(openapi, openapi_path))
        return {**report.to_dict(), "compatible": report.compatible}

    @server.tool()
    def check_openapi_drift(
        openapi: str = "",
        base_url: str = "",
        include_unsafe: bool = False,
        openapi_path: str | None = None,
    ) -> dict[str, Any]:
        """Call a running provider's GET operations and check the responses still match its OpenAPI.

        Set include_unsafe only for test environments: it also calls POST/PUT/PATCH/DELETE.
        """
        from .openapi import drift_check

        report = drift_check(_spec(openapi, openapi_path), _url(base_url, "base_url"), include_unsafe=include_unsafe)
        return {**report.to_dict(), "ok": report.ok}

    @server.tool()
    def diff_openapi(
        old_openapi: str = "",
        new_openapi: str = "",
        contracts: list[str] | None = None,
        old_openapi_path: str | None = None,
        new_openapi_path: str | None = None,
        contract_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        """Compare two versions of an OpenAPI document and classify every change.

        With consumer contracts (as texts or paths), each breaking change lists the consumer
        interactions it breaks; "ok" is false when at least one consumer is affected.
        """
        from .diff import analyse

        old = _spec(old_openapi, old_openapi_path, "old openapi")
        new = _spec(new_openapi, new_openapi_path, "new openapi")
        parsed = [_contract(text, None) for text in contracts or []]
        parsed += [_contract(None, path) for path in contract_paths or []]
        report = analyse(old, new, parsed or None)
        return {**report.to_dict(), "ok": report.ok}

    @server.tool()
    def generate_contract_from_openapi(
        openapi: str = "",
        consumer: str = "consumer",
        provider: str = "provider",
        operation_ids: list[str] | None = None,
        openapi_path: str | None = None,
    ) -> dict[str, Any]:
        """Generate a starter contract (YAML) from an OpenAPI document.

        Trim the result to the fields the consumer really reads before using it.
        """
        from .openapi import contract_from_openapi

        generated = contract_from_openapi(
            _spec(openapi, openapi_path), consumer, provider, operation_ids=operation_ids or None
        )
        return {
            "contract_yaml": generated.to_yaml(),
            "interactions": [i.id for i in generated.interactions],
            "lint": generated.lint(),
        }

    @server.tool()
    def can_i_deploy(pacticipant: str, version: str, environment: str, broker: str | None = None) -> dict[str, Any]:
        """Ask the broker whether this version of a consumer or provider is safe to deploy to an environment.

        broker is a broker URL or a SQLite file inside the project folder; by default
        $CONTRACTSENTINEL_BROKER or .contractsentinel/broker.db.
        """
        with _broker(broker) as store:
            decision = store.can_i_deploy(pacticipant, version, environment)
        return {**decision.to_dict(), "ok": decision.ok}

    @server.tool()
    def import_pact(pact_json: str = "", pact_path: str | None = None) -> dict[str, Any]:
        """Convert a Pact v2/v3 JSON file into a ContractSentinel contract (YAML), with warnings."""
        from .pact import import_pact as do_import

        data = _json(pact_json, pact_path, "pact json")
        try:
            contract, warnings = do_import(data)
        except (ValueError, KeyError, TypeError) as exc:
            raise ToolError(f"not a usable Pact file: {exc}") from exc
        return {
            "contract_yaml": contract.to_yaml(),
            "interactions": [i.id for i in contract.interactions],
            "messages": [m.id for m in contract.messages],
            "warnings": warnings,
        }

    @server.tool()
    def export_pact(
        contract: str = "", spec_version: str = "3.0.0", contract_path: str | None = None
    ) -> dict[str, Any]:
        """Convert a ContractSentinel contract to a Pact file.

        "warnings" names every rule Pact cannot express ($optional, $nullable, $enum, ...).
        """
        from .pact import export_pact as do_export

        if spec_version not in ("2.0.0", "3.0.0"):
            raise ToolError("spec_version must be 2.0.0 or 3.0.0")
        pact, warnings = do_export(_contract(contract, contract_path), spec_version=spec_version)
        return {"pact": pact, "warnings": warnings}

    @server.tool()
    def record_contract_from_har(
        har_json: str = "",
        consumer: str = "consumer",
        provider: str = "provider",
        base_url: str | None = None,
        har_path: str | None = None,
    ) -> dict[str, Any]:
        """Build a contract from recorded browser or proxy traffic (a HAR file).

        Fields missing in some responses become $optional and observed nulls become $nullable.
        """
        from .recorder import record_from_har

        data = _json(har_json, har_path, "har json")
        try:
            contract = record_from_har(data, consumer, provider, base_url=base_url)
        except (ValueError, KeyError, TypeError) as exc:
            raise ToolError(f"not a usable HAR file: {exc}") from exc
        return {
            "contract_yaml": contract.to_yaml(),
            "interactions": [i.id for i in contract.interactions],
            "lint": contract.lint(),
        }

    @server.resource("contractsentinel://matchers", name="matchers", mime_type="text/plain")
    def matchers_reference() -> str:
        """The ContractSentinel contract format and matcher reference."""
        return MATCHERS_REFERENCE

    @server.prompt()
    def review_contract_failure(report_json: str) -> str:
        """Explain a failed ContractSentinel check and propose the smallest safe fix."""
        try:
            data = json.loads(report_json)
        except json.JSONDecodeError:
            data = None
        digest = _failure_digest(data)
        body = "Failures found in the report:\n" + "\n".join(digest) if digest else "Report:\n" + report_json[:6000]
        return (
            "You are reviewing a failed ContractSentinel contract check.\n\n"
            f"{body}\n\n"
            "For each failure:\n"
            "1. Say in one sentence what broke and where (the JSON path or operation).\n"
            "2. Decide who should change: the provider (it broke a promise consumers rely on), the "
            "consumer contract (it asks for more than the consumer needs, for example a field that "
            "should be $optional or $nullable, or an $enum that is too narrow), or the test setup "
            "(a missing provider state, a failing state or message hook, a connection error).\n"
            "3. Give the exact fix: a contract YAML snippet using ContractSentinel matchers, or the "
            "provider change.\n\n"
            "Finish with the safest order of changes so that can-i-deploy passes without breaking "
            "consumers already in production. The matcher reference is the resource "
            "contractsentinel://matchers."
        )

    return server


def main() -> None:
    """Run the MCP server on stdio."""
    create_server().run()


if __name__ == "__main__":
    main()
