# ContractSentinel architecture

ContractSentinel is an open-source contract testing kit. A **consumer** writes down
what it needs from a **provider** as a contract. The kit gives the consumer a mock
to test against and checks the real provider against the same contract. A
**broker** records who verified what, so **can-i-deploy** can answer "is it safe
to ship this version to this environment?"

It aims to fix the main problems with Pact and PactFlow (see `docs/pactflow-gaps.md`).

## 1. Goals → design decisions

| # | Problem with Pact / PactFlow | Design decision | Module |
|---|------------------------------|-----------------|--------|
| G1 | Contracts are written by hand inside unit tests, with a Pact library and DSL per language | Contracts are plain YAML/JSON that any language can use over HTTP. They can also be **recorded** from live traffic or a HAR file, or **generated** from OpenAPI | `contract`, `recorder`, `openapi` |
| G2 | No optional-field matcher ("contract by example") | Matchers: `$optional`, `$nullable`, `$oneOf`, `$regex`, `$enum`, `$format`, ranges, `$eachLike`, `$like`, `$strict` | `matchers` |
| G3 | Provider states are painful, and failures are hard to diagnose | One HTTP state-hook protocol for any language, or Python callables. A **preflight** lists every missing state handler up front. Mismatches show JSON path, expected vs actual, and the rule that failed | `verifier`, `http_match` |
| G4 | Bi-directional testing trusts the provider's OpenAPI as written, and some discriminator features aren't supported | Full JSON Schema validation, including `discriminator.mapping` and implicit discriminator values, plus a **drift check** of the OpenAPI against the running provider | `openapi` |
| G5 | Breaking changes are only caught for consumers who have published a contract | **OpenAPI diff** (old vs new) that classifies changes and maps each one to the consumer interactions it breaks | `diff` |
| G6 | Paid per-seat broker, or a self-hosted broker to maintain | Built-in broker on one SQLite file, with an optional bearer token. The same API works **in-process on a local file**, so no server is needed | `broker.*` |
| G7 | Async messages are a weak spot | Message contracts (payload and metadata) verified through an HTTP hook or Python callables | `contract`, `verifier` |
| G8 | Lock-in and high switching cost | Import and export Pact v2/v3 files. Export reports exactly what Pact cannot express | `pact` |
| G9 | CI integration is complex | One CLI with stable exit codes, plus JUnit, Markdown and JSON reports and a GitHub Actions example | `cli`, `reports` |
| G10 | AI assistants need access | An MCP server exposing lint, verify, OpenAPI check, diff, generate, can-i-deploy and Pact import/export | `mcp_server` |
| G11 | Contracts drift from consumer code | The mock server reports **unused interactions** and **unmatched calls**, so consumer tests fail when the contract and the code disagree | `mock_server` |

Non-goals for v0.1: a GUI, gRPC/protobuf, GraphQL-specific matching (GraphQL over HTTP POST works as JSON), and AsyncAPI documents.

## 2. Component map

```
                 ┌───────────── contractsentinel (Python package) ──────────────┐
 consumer team   │                                                              │   provider team
 ─────────────   │  matchers ◄── contract ◄──┬── http_match ◄── mock_server     │   ─────────────
 writes/records  │  (shared core)            │                 verifier ────────┼──► running provider
 contract YAML ──┼──────────────────────────►├── recorder                       │     (+ state hook)
                 │                           ├── openapi (check/drift/generate) │
 consumer tests ─┼──► mock_server            ├── diff (breaking + impact)       │◄── OpenAPI v1 / v2
                 │                           ├── pact (import/export)           │
                 │  reports (JUnit)          └── broker.store ◄─ broker.server  │
                 │                                    ▲         broker.client   │
                 │  cli ─────────── uses everything ──┘                         │
                 │  mcp_server ──── uses everything                             │
                 └──────────────────────────────────────────────────────────────┘
```

Module groups:

| Group | Files |
|-------|-------|
| **Shared core** | `matchers.py`, `contract.py`, `refs.py` (`$ref` resolution), `schema/`, `_server.py`, `reports.py`, `__init__.py` |
| **Core engine** | `http_match.py`, `mock_server.py`, `verifier.py`, `recorder.py` |
| **Platform** | `openapi.py`, `diff.py`, `pact.py`, `broker/` (`store.py`, `server.py`, `client.py`) |
| **Developer experience** | `cli.py`, `__main__.py`, `mcp_server.py`, `examples/`, `docs/`, `.github/workflows/ci.yml`, `Dockerfile` |

Each group has its own tests in `tests/test_<module>.py`. Cross-module behaviour is covered by
`tests/test_integration.py` and `tests/test_robustness.py` (seeded fuzz tests of the matcher engine).

## 3. Conventions

- Python ≥ 3.10. Every module starts with `from __future__ import annotations`.
- Allowed runtime dependencies (no others): `pyyaml`, `httpx`, `starlette`, `uvicorn`, `jsonschema`, `mcp>=2` (in mcp 2.x the server class is `from mcp.server.mcpserver import MCPServer`; the client is `from mcp import Client`).
- Run tests with `python3 -m pytest` from the repo root (`pyproject.toml` puts `src` and `.` on the path). Lint with `ruff check src tests examples`. Both must be clean.
- Tests touch only `127.0.0.1`. To run an ASGI app on a real port use `contractsentinel._server.BackgroundServer(app)` (context manager with `.url`). For in-process HTTP, `starlette.testclient.TestClient` is fine.
- Report objects all have `to_dict()` (JSON-safe), `to_text()` (terminal), `to_markdown()`, and where it makes sense `to_junit_xml()` built with `contractsentinel.reports.junit_xml`.
- Human-facing messages say what is wrong, where (JSON path), what was expected and what was found.

## 4. Shared core

### `matchers.py`
```python
MISSING                     # sentinel: field absent (≠ None/null)
Mismatch(path, message, expected="", actual=None, rule="")   # frozen; .to_dict(); str() is readable
MatchOptions(strict=False, max_mismatches=50)
is_matcher(spec) -> bool;  is_optional(spec) -> bool;  is_nullable(spec) -> bool
match(spec, actual, path="$", options=None) -> list[Mismatch]     # [] == matches
matches(spec, actual, options=None) -> bool
example_of(spec, *, include_optional=True) -> Any               # representative value
lint(spec, path="$") -> list[str]                               # problems with the spec itself
infer_spec(samples: list[Any]) -> spec                          # optional/nullable/format inference
walk_fields(spec, path="$") -> list[tuple[str, spec]]           # every field path, arrays as [*]
describe(spec) -> str;  json_type(v) -> str;  type_matches(t, v) -> bool;  inferred_type(spec) -> str|None
check_format(fmt, value) -> bool;  child_path(path, key) -> str
```
Matcher keys: `$type $example $regex $enum $format $min $max $minLength $maxLength $optional $nullable $eachLike $minItems $maxItems $oneOf $like $fields $strict $equals $description`.
`$eachLike` defaults to `$minItems: 1`, so an empty array never passes unverified.

### `contract.py`
```python
Contract(consumer, provider, interactions: list[Interaction], messages: list[MessageInteraction], metadata: dict)
  .load(path) / .loads(text) / .from_dict(d)   # raise ContractError
  .to_dict() / .to_yaml() / .to_json() / .dump(path) / .content_hash()
  .interaction(id) / .message(id) / .provider_states / .lint() -> list[str]
Interaction(id, description, request: HttpRequest, response: HttpResponse, given: list[ProviderState], strict: bool|None)
HttpRequest(method, path, query: dict, headers: dict, body=MISSING)
  .example_path / .example_query() / .example_headers() / .example_body()
HttpResponse(status, headers: dict, body=MISSING) .example_headers() / .example_body()
MessageInteraction(id, description, payload, channel="", metadata: dict, given: list[ProviderState])
ProviderState(name, params: dict)
load_contracts(path) -> list[Contract]        # file or directory
lint_text(text) -> list[str]                  # YAML syntax + JSON Schema + semantic lint (use this for `lint`)
lint_file(path) -> list[str]
```
Unknown keys (typos such as `methd`) raise `ContractError` with a "did you mean" hint. They are never silently ignored.

### `schema/` (JSON Schema for contract files)
`contract_json_schema() -> dict` and `schema_errors(data) -> list[str]`. The file is `schema/contract.schema.json` (draft 2020-12). Editors in any language can point yaml-language-server at it.
`request.path` is a literal string or a matcher with `$regex` + `$example`. Query values are strings (literal or matcher); a list literal means a repeated parameter.

### `_server.py`
`BackgroundServer(app, host="127.0.0.1", port=None)` is a context manager with `.url`, `.start()` and `.stop()`. `free_port()`.

### `reports.py`
`JUnitCase(name, classname, time_s=0.0, failure_message=None, failure_text="", skipped=None)`, `junit_xml(suite_name, cases) -> str`, `status_word(passed)`.

## 5. Core engine

### `http_match.py`
```python
parse_body(raw: bytes, content_type: str | None) -> Any
    # b"" -> MISSING; JSON when the content type is */json or */*+json, or when raw parses as JSON; else str
normalise_headers(headers: Mapping[str, str]) -> dict[str, str]   # lower-case names
match_request(expected: HttpRequest, *, method: str, path: str, query: Mapping[str, list[str]],
              headers: Mapping[str, str], body: Any) -> list[Mismatch]
    # method exact (case-insensitive); path: literal == or matcher on the path string (path "$.path")
    # query: every expected param must be present and match; params the contract does not list are a mismatch
    #        ("$.query.<name>"); single-valued params are compared as strings
    # headers: names case-insensitive; only headers the contract lists are checked ("$.headers.<name>");
    #          a literal Content-Type / Accept compares media types only (ignores ;charset=...)
    # body: skipped when expected.body is MISSING, otherwise matchers.match(expected.body, body, "$.body")
match_response(expected: HttpResponse, *, status: int, headers: Mapping[str, str], body: Any,
               strict: bool = False) -> list[Mismatch]
    # status exact ("$.status"); headers as above; body via matchers with MatchOptions(strict=strict)
```

### `mock_server.py` (consumer side)
```python
create_mock_app(contracts: Contract | list[Contract]) -> MockApp   # MockApp is an ASGI app
MockApp.ledger -> MockLedger                                       # thread-safe record of calls
MockServer(contracts, port: int | None = None)     # context manager running MockApp via BackgroundServer
  .url, .report() -> MockReport, .assert_all_used(), .set_states(list[str]), .reset()
MockReport(used: list[str], unused: list[str], unmatched: list[dict])   # .ok, .to_dict(), .to_text()
```
Behaviour:
- A request matches an interaction when `match_request` returns no mismatches. The mock replies with the response's `status`, `example_headers()` and `example_body()` (JSON-encoded, with `Content-Type: application/json` if no content type is given).
- If several interactions match, prefer one whose `given` state names are all active. Active states are set with `POST /__contractsentinel/state {"states": [...]}` or the request header `X-ContractSentinel-State: name1; name2`. Otherwise take the first in file order.
- No match: HTTP **500**, JSON `{"error": "no interaction matched", "request": {...}, "closest": {"id": ..., "mismatches": [...]}}`. The call is recorded as unmatched.
- Admin endpoints: `GET /__contractsentinel/report`, `POST /__contractsentinel/reset`, `POST /__contractsentinel/state`, `GET /__contractsentinel/interactions`.
- `assert_all_used()` raises `AssertionError` listing unused interaction ids and unmatched calls.

### `verifier.py` (provider side)
```python
ProviderVerifier(base_url: str, *, state_url: str | None = None,
                 state_handlers: Mapping[str, Callable[[dict], object]] | None = None,
                 teardown: Callable[[], object] | None = None,
                 message_handlers: Mapping[str, Callable[[], Any]] | None = None,  # returns payload or (payload, metadata)
                 message_url: str | None = None,
                 strict: bool = False, timeout: float = 10.0,
                 extra_headers: Mapping[str, str] | None = None,   # e.g. auth, added to every request
                 provider_version: str | None = None)
  .preflight(contract) -> list[str]      # missing state handlers / no state config / no message source, all at once
  .verify(contract) -> VerificationReport
InteractionResult(interaction_id, description, kind: "http" | "message", passed: bool,
                  mismatches: list[Mismatch], error: str | None, duration_ms: float,
                  request: dict, response: dict)
VerificationReport(consumer, provider, provider_version, content_hash, results, started_at, finished_at)
  .pending (set by `verify --allow-pending`), .passed, .ok (passed or pending; decides the exit code),
  .outcome ("PASS" | "FAIL" | "PENDING"), .summary() -> dict(total, passed, failed), .to_dict(), VerificationReport.from_dict(d),
  .to_text(), .to_markdown(), .to_junit_xml()
```
- **State hook protocol (any language):** `POST {state_url}` with JSON `{"action": "setup"|"teardown", "state": name, "params": {...}, "consumer": ..., "provider": ...}`. Any 2xx counts as success. Setup runs for each state before the interaction; teardown runs after it, once per state, in reverse order. A failed setup is an interaction error naming the state.
- Python `state_handlers[name](params)` run for setup and `teardown()` after each interaction.
- An interaction that has states, with no `state_url` and no matching handler, fails with "no handler for provider state 'X'". `preflight` reports these before anything runs.
- Requests are built from `example_path`, `example_query()`, `example_headers()` plus `extra_headers`, and `example_body()` sent as JSON unless a text content type is declared.
- `strict` per interaction (`Interaction.strict`) overrides the verifier default.
- **Message hook protocol:** `POST {message_url}` with JSON `{"id", "description", "channel", "states": [{"state", "params"}]}`. Expect 200 JSON `{"payload": ..., "metadata": {...}}`. The payload is matched at `$.payload` and the metadata at `$.metadata`.
- Connection errors are interaction errors ("provider not reachable at …"), never crashes.

### `recorder.py`
```python
Exchange(method, path, query: dict[str, list[str]], request_headers: dict, request_body,
         status, response_headers: dict, response_body)
RecordingProxy(upstream: str, consumer: str, provider: str, *, timeout: float = 30.0)
  .app (ASGI: forwards every request to upstream with httpx, returns the real response, records an Exchange)
  .exchanges -> list[Exchange]
  .build_contract() -> Contract
record_from_har(har: str | Path | dict, consumer: str, provider: str, *, base_url: str | None = None) -> Contract
build_contract_from_exchanges(exchanges, consumer, provider) -> Contract
```
Contract building: group by (method, path template, status). In the template, numeric segments become `\d+` and UUID segments become a UUID pattern. A templated path is written as `{$regex: "^/products/\\d+$", $example: <first path>}`. Response and request bodies come from `matchers.infer_spec` over every sample in the group, so fields missing in some samples become `$optional` and observed nulls make a field `$nullable`. Only `Content-Type` is kept from the response headers and only `Content-Type`/`Accept` from the request. Ids are slugs such as `get-products-id-200`, made unique with a suffix if needed.

## 6. Platform

### `openapi.py`
```python
load_spec(source: str | Path | dict) -> dict          # path, YAML/JSON text, or dict; validates "openapi": "3.x"
class OpenAPI:
    OpenAPI(spec: dict) / OpenAPI.from_source(source)
    .version -> str
    .operations() -> list[Operation]
    .find_operation(method: str, concrete_path: str) -> Operation | None   # matches templates like /products/{id}
    .response_schema(op, status: int, content_type="application/json") -> dict | None  # exact, then "2XX", then "default"
    .request_schema(op, content_type="application/json") -> dict | None
    .json_schema(schema) -> dict       # OAS 3.0 -> JSON Schema 2020-12 (nullable, exclusiveMin/Max), refs resolved
Operation(method, path_template, operation_id, parameters: list[dict], request_body: dict | None,
          responses: dict, raw: dict)
Finding(severity: "error" | "warning", interaction_id: str, location: str, path: str, message: str)
CompatibilityReport(consumer, provider, findings, checked: int)   # .compatible (no errors), to_dict/to_text/to_markdown/to_junit_xml
check_compatibility(contract: Contract, spec) -> CompatibilityReport
DriftFinding(severity, method, path, status: int | None, message, details: list[str])
DriftReport(base_url, findings, checked: int, skipped: list[str])  # .ok, to_dict/to_text/to_markdown/to_junit_xml
drift_check(spec, base_url: str, *, headers=None, include_unsafe=False, timeout=10.0) -> DriftReport
contract_from_openapi(spec, consumer: str, provider: str, *, operation_ids: list[str] | None = None) -> Contract
schema_to_spec(schema: dict, api: OpenAPI) -> spec    # JSON Schema -> ContractSentinel matchers
```
`check_compatibility` (bi-directional, both directions), per interaction:
1. The operation exists for method + `example_path` (error otherwise). The response status is documented (exact, `NXX`, or `default`; error otherwise).
2. Required query parameters are present in the contract (error). Query params the contract sends that the spec doesn't document are a warning.
3. **Request body (consumer sends, provider accepts):** provider-required fields the consumer may not send → error. A consumer field the provider doesn't document → error if `additionalProperties: false`, else warning. Incompatible type → error. Consumer enum values not all accepted by the provider → error. Consumer may send null where the provider doesn't allow it → error. Also validate `example_body()` against the schema with `jsonschema` (Draft 2020-12 plus format checker).
4. **Response body (provider sends, consumer reads):** a consumer field the provider doesn't document → error. A field the consumer needs (non-optional) that the provider doesn't list as required → error ("provider may omit"). Provider type not compatible with the consumer's (integer→number is fine, number→integer is not) → error. Provider enum has values outside the consumer's enum → error. Provider is nullable but the consumer isn't → error. Also validate the consumer's response example against the schema.
5. `allOf` is merged. For `oneOf`/`anyOf` with a `discriminator`, pick the variant from the consumer's discriminator value using `mapping` or the implicit schema name. Without a discriminator, the consumer must be compatible with at least one variant (warn if not with all).

`drift_check`: call every GET operation (other methods only if `include_unsafe`), filling path and query parameters from `example`/`examples`/schema `example`/`default`/the first `enum` value. Skip operations with a required parameter and no example (add to `skipped`). Each response must have a documented status and validate against its schema → otherwise a finding.

### `diff.py`
```python
Change(severity: "breaking" | "non-breaking", category: str, method: str, path: str,
       location: str,   # "operation" | "request.query" | "request.body" | "response.<status>.body" | ...
       field: str,      # JSON path within the body ("$.price", "$.items[*].id"), "" for operation-level
       message: str)
diff_specs(old, new) -> list[Change]
Impact(change: Change, affected: list[dict])        # dict: consumer, interaction_id, field
DiffReport(changes, impacts)
  .breaking -> list[Change]; .blocking -> list[Impact]   # breaking changes with at least one affected consumer
  .ok -> bool (no blocking), to_dict/to_text/to_markdown
analyse(old, new, contracts: list[Contract] | None = None) -> DiffReport
```
Breaking rules. **Operation level:** path or operation removed; a 2xx response removed; a new required parameter. **Response body:** property removed; property no longer required; type changed (except integer→number widening in a *request*); enum values added; became nullable; array item changes recursively. **Request body:** new required property; type changed; enum values removed; no longer nullable; `additionalProperties` changed to false. **Validation rules:** a request (or parameter) rule that gets stricter (`maxLength`/`maximum`/`maxItems` lowered or added, `minLength`/`minimum`/`minItems` raised or added, `pattern`/`format` added or changed, `multipleOf`, `uniqueItems`) is breaking; a response rule that gets looser is breaking. Impact analysis checks the consumer's own matchers (`$maxLength`, `$max`, `$regex`, `$format`, literal and `$enum` values) before blaming a consumer. Everything else, such as an added endpoint or added optional property, is non-breaking.

Impact: a change affects an interaction when method + path template match the interaction's `example_path` and (for field-level changes) the field, or one of its ancestors or descendants, appears in `matchers.walk_fields` of the interaction's response or request body. Operation-level changes affect every interaction on that operation.

### `pact.py`
```python
import_pact(pact: dict | str | Path) -> tuple[Contract, list[str]]   # warnings
export_pact(contract: Contract, *, spec_version: str = "3.0.0") -> tuple[dict, list[str]]
```
Import supports Pact v2 (`matchingRules` with `$.body...` keys, `providerState`) and v3 (`matchingRules.body` / `matchers` arrays, `providerStates` with params, `messages`). Mappings: `type` → `$like`/`$type` (with `min`/`max` on arrays → `$eachLike` + `$minItems`/`$maxItems`); `regex` → `$regex`; `integer`/`decimal`/`number` → `$type`; `include` → `$regex`; `equality` → literal; anything else becomes a literal plus a warning. Export is the reverse. Things Pact can't express (`$optional`, `$nullable`, `$oneOf`, `$enum`, `$format` without a regex, `$min`/`$max`) export as their example value, with a warning naming each path. This shows the gap honestly.

### `broker/` (SQLite, also usable in-process)
```python
# broker/store.py
BrokerStore(path: str | Path = ":memory:")      # thread-safe; creates tables on first use
  .publish_contract(contract: Contract, version: str, branch: str | None = None) -> dict  # {consumer, provider, version, content_hash, created, content_changed}
  .get_contract(consumer, provider, version) -> Contract | None
  .contracts_for_verification(provider: str, branches: tuple[str, ...] = ("main",)) -> list[ContractToVerify]
       # latest contract per consumer on each branch + contracts of consumer versions currently deployed anywhere;
       # deduplicated by content_hash, with reasons merged
  .record_verification(*, provider, provider_version, consumer, content_hash, success: bool,
                       results: dict | None = None, branch: str | None = None) -> dict
  .record_deployment(pacticipant, version, environment) -> dict   # replaces the previous active deployment in env
  .deployed_version(pacticipant, environment) -> str | None
  .publish_spec(provider, version, spec: dict, branch: str | None = None) -> dict
  .can_i_deploy(pacticipant, version, environment) -> DeployDecision
  .matrix(consumer: str | None = None, provider: str | None = None) -> list[dict]
  .pacticipants() -> list[dict]
  .pairs(max_rows=10) -> list[dict];  .deployments() -> list[dict]      # for the HTML page
ContractToVerify(consumer, version, branch, content_hash, contract: Contract, reasons: list[str], pending: bool)
       # pending: no version of the provider ever verified this content_hash successfully
MatrixRow(consumer, consumer_version, provider, provider_version, ok: bool, reason: str)
DeployDecision(ok, pacticipant, version, environment, rows: list[MatrixRow])   # to_dict/to_text/to_markdown
```
can-i-deploy (version unknown to the broker → not ok):
- **As consumer:** for each provider this version has a contract with, find the provider version deployed in the environment. None deployed → ok ("not deployed in env"). Otherwise ok if that provider version has a **successful verification of this content_hash**. If not, ok if that provider version has a published spec and `openapi.check_compatibility` passes (reason: "compatible with provider OpenAPI (bi-directional)"). Otherwise not ok, with a clear reason (verification failed / never verified).
- **As provider:** for each consumer deployed in the environment that has a contract with this provider at its deployed version, ok only if this provider version successfully verified that content_hash.
- Verifications are keyed by content_hash, so re-publishing an unchanged contract needs no new verification.

```python
# broker/server.py
create_broker_app(store: BrokerStore, token: str | None = None, *, webhooks: WebhookSender | None = None) -> Starlette
# broker/page.py: render_page(pacticipants, pairs, deployments) -> str      # the read-only page at /
# broker/webhooks.py
WebhookSender(urls, *, secret=None, timeout=5.0, attempts=3, retry_delay=1.0)
  .send(event, data)      # queues and returns; one background thread per URL
  .close(timeout=10.0)    # delivers what is queued; called on shutdown
```
Webhook URLs come only from the operator (`--webhook`, `$CONTRACTSENTINEL_WEBHOOKS`), never from a request.
JSON endpoints. If a token is set, every endpoint except `GET /health` needs `Authorization: Bearer <token>`.
`GET /health`, `GET /` (read-only HTML page), `POST /contracts` `{contract, version, branch}`,
`GET /contracts/{consumer}/{provider}/{version}`, `GET /providers/{provider}/contracts-for-verification?branch=main`,
`POST /verifications`, `POST /deployments`, `POST /specs`,
`GET /can-i-deploy?pacticipant=&version=&environment=`, `GET /matrix?consumer=&provider=`, `GET /pacticipants`.

```python
# broker/client.py
RemoteBroker(url: str, token: str | None = None)   # same methods and return types as BrokerStore
open_broker(target: str | None = None, token: str | None = None) -> BrokerStore | RemoteBroker
    # http(s)://... -> RemoteBroker; anything else is a SQLite file path (parent dirs created).
    # target None -> env CONTRACTSENTINEL_BROKER, then ".contractsentinel/broker.db"; token None -> env CONTRACTSENTINEL_BROKER_TOKEN
# broker/__init__.py re-exports BrokerStore, RemoteBroker, open_broker, create_broker_app, DeployDecision, MatrixRow, ContractToVerify
```

## 7. Developer experience

### CLI: `contractsentinel` (`cli.py`, `main(argv=None) -> int`)
Exit codes: `0` success, `1` check failed (verification, compatibility, drift, blocking diff, can't deploy, unused mock interactions), `2` usage or contract error.
```
contractsentinel lint CONTRACT...
contractsentinel mock CONTRACT... [--port 8080]                       # serve until Ctrl-C
contractsentinel verify (CONTRACT | --broker TARGET --provider NAME) --base-url URL
                     [--state-url URL] [--message-url URL] [--header 'K: V']... [--strict]
                     [--provider-version V --branch B --publish] [--allow-pending] [--format text|json|markdown] [--junit FILE]
contractsentinel record --upstream URL --consumer C --provider P --out FILE [--port 9000]   # proxy until Ctrl-C, then write
contractsentinel record --har FILE --consumer C --provider P --out FILE [--base-url URL]
contractsentinel openapi check CONTRACT SPEC [--format ...] [--junit FILE]
contractsentinel openapi drift SPEC --base-url URL [--header ...] [--include-unsafe] [--format ...]
contractsentinel openapi generate SPEC --consumer C --provider P [--operation ID]... --out FILE
contractsentinel diff OLD_SPEC NEW_SPEC [--contracts PATH]... [--broker TARGET --provider NAME] [--format ...]
contractsentinel broker serve [--db FILE] [--host 127.0.0.1] [--port 9292] [--token T] [--webhook URL]...
contractsentinel publish CONTRACT --version V [--branch B] [--broker TARGET]
contractsentinel publish-spec SPEC --provider P --version V [--branch B] [--broker TARGET]
contractsentinel record-deployment PACTICIPANT VERSION ENVIRONMENT [--broker TARGET]
contractsentinel can-i-deploy PACTICIPANT VERSION --to ENVIRONMENT [--broker TARGET] [--format ...]
contractsentinel pact import PACT_FILE --out FILE
contractsentinel pact export CONTRACT --out FILE
contractsentinel mcp                                                  # MCP server on stdio
```
`python -m contractsentinel` runs the same CLI (`__main__.py`).

### MCP server (`mcp_server.py`)
`create_server() -> MCPServer` and `main()` (stdio). Inputs are content strings, so assistants can pass file contents directly. Optional `*_path` arguments are read only if they resolve inside `CONTRACTSENTINEL_ROOT` (default: the current working directory). Tools return JSON-safe dicts.
`lint_contract(contract)`, `verify_provider(contract, base_url, state_url=None, strict=False)`,
`check_openapi_compatibility(contract, openapi)`, `diff_openapi(old_openapi, new_openapi, contracts=None)`,
`generate_contract_from_openapi(openapi, consumer, provider, operation_ids=None)`,
`can_i_deploy(pacticipant, version, environment, broker=None)`, `import_pact(pact_json)`, `export_pact(contract)`.
Plus resource `contractsentinel://matchers` (matcher reference text) and prompt `review_contract_failure(report_json)`.

### Demo (`examples/demo/`), the working model
- `product_service.py`: `create_app(variant: str = "v1") -> Starlette`. A product API: `GET /products?category=`, `GET /products/{id}` (200/404), `POST /products` (201), plus the state hook `POST /_contract/state` and the message hook `POST /_contract/messages` (`product-price-changed` event). **v2 has a breaking change:** `price` is renamed to `unit_price` and `currency` gains a value the consumer doesn't accept.
- `openapi/product-service.v1.yaml` matches v1 exactly. `openapi/product-service.v2.yaml` documents v2.
- `web_shop/client.py`: `ProductClient(base_url)` built on httpx: `get_product(id)`, `list_products(category=None)`, `create_product(...)`. It raises `ProductNotFound` on 404.
- `contracts/web-shop--product-service.yaml`: the consumer's contract, using `$optional`, `$nullable`, `$enum`, `$format`, `$eachLike` and a message.
- `web_shop/test_client_contract.py`: pytest tests of `ProductClient` against `MockServer`, ending with `assert_all_used()`.
- `run_demo.py`: `main() -> int`. Runs the whole story with a temporary SQLite broker, **asserting each expected outcome** and printing a step-by-step log:
  1. lint the contract → clean
  2. consumer tests against the mock → pass, all interactions used
  3. publish contract `web-shop 1.0.0` (main)
  4. start provider v1 → verify (with state and message hooks) → PASS → record verification `product-service 1.0.0`
  5. record deployments to `production` (product-service 1.0.0) → `can-i-deploy web-shop 1.0.0 --to production` → YES
  6. OpenAPI compatibility of the contract vs v1 spec → compatible; drift of the v1 spec vs live v1 → no drift
  7. start provider v2 → verify → FAIL, with mismatches naming `$.body.price` → record failed verification `product-service 2.0.0` → `can-i-deploy product-service 2.0.0 --to production` → NO, naming web-shop
  8. drift of the **v1 spec vs live v2** → drift found (the spec no longer describes reality)
  9. `diff v1 → v2` with the contract → breaking changes, blocking impact on `web-shop`
  10. export the contract to Pact → warnings list what Pact cannot express
  Returns 0 only if every expected outcome happened.

### Docs and CI
`README.md` (pitch, quickstart, 5-minute tour, CLI reference, MCP setup for Claude Desktop / Claude Code / Cursor, comparison table), `docs/pactflow-gaps.md` (each gap, with source links and how ContractSentinel handles it, written fairly), `docs/contract-format.md` (full matcher reference), `docs/ci.md` and `examples/ci/github-actions.yml` (consumer pipeline + provider pipeline + can-i-deploy gate), `.github/workflows/ci.yml` (ruff + pytest + demo on Python 3.10–3.13).

## 8. Release validation gate

A version ships only when all of these pass (CI runs 1–4 on Python 3.10–3.13):
1. `ruff check src tests examples` is clean.
2. `python -m pytest --cov=contractsentinel --cov-fail-under=90` is all green (coverage at or above 90%).
3. `python examples/demo/run_demo.py` exits 0, with all 10 expected outcomes asserted.
4. `python examples/polyglot/run_polyglot.py --require-all` passes: a JavaScript consumer against the mock, Node.js and Go
   providers verified through the CLI, and a deliberately broken release that must be rejected.
5. The Docker image builds and its smoke test passes (CI `docker` job).
6. MCP smoke test: a real MCP client lists the tools and calls them over stdio.
