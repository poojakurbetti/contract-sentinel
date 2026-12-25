# ContractSentinel

**Open-source contract testing for HTTP APIs and messages, from any language.**

Contract testing catches the moment a provider change would break a consumer, before
anything is deployed. The consumer writes down what it needs as a *contract*.
ContractSentinel turns that contract into a mock for the consumer's tests, checks the real
provider against it, and keeps a record of who verified what. Then `can-i-deploy` can
answer one question in CI: *is it safe to ship this version to this environment?*

ContractSentinel is inspired by Pact and aims to fix the problems teams most often report
with Pact and PactFlow ([details and sources](docs/pactflow-gaps.md)):

- **Contracts are plain YAML or JSON.** Write them by hand, record them from real traffic
  or a HAR file, or generate them from OpenAPI. No per-language DSL. A JSON Schema gives
  autocomplete and validation in any editor. Shared specs live in one place and are
  reused with `$ref`, across files too.
- **Optional and nullable fields are first-class:** `$optional`, `$nullable`, `$oneOf`,
  `$enum`, `$format`, ranges, `$eachLike` and more.
- **Provider states work in any language** through one HTTP hook. A *preflight* lists
  every missing state handler before anything runs. Mismatches name the JSON path, what
  was expected, what was found, and the rule that failed.
- **OpenAPI support is built in and open source:** bi-directional compatibility (with
  `discriminator.mapping`), a **drift check** of the spec against the running service,
  and an **OpenAPI diff** that names the consumers each breaking change would break.
- **The broker is one SQLite file.** Run it as a small HTTP server with an optional token,
  or point the CLI straight at the file. No server is needed.
- **No lock-in.** Import and export Pact v2/v3 files. The export lists exactly what Pact
  cannot express.
- **Made for CI and AI assistants:** stable exit codes, JUnit/Markdown/JSON reports, a
  GitHub Actions example, `contractsentinel doctor`, and an MCP server for Claude, Cursor and
  other assistants.

> ContractSentinel is an independent project. It is not affiliated with, endorsed by or
> connected to Pact, the Pact Foundation, PactFlow or SmartBear. Names are used only to
> compare approaches.

## Install

```bash
pip install contract-sentinel          # Python 3.10+
contractsentinel --version
contractsentinel doctor                # checks Python, dependencies and (optionally) your setup
```

This installs the latest release from [PyPI](https://pypi.org/project/contract-sentinel/).
Pending contracts, webhooks and the detailed broker page are newer than release 0.1.0. Until
the next release, get them straight from GitHub:

```bash
pip install "git+https://github.com/poojakurbetti/contract-sentinel.git"
```

From a clone, with the demo and the test tools:

```bash
git clone https://github.com/poojakurbetti/contract-sentinel.git
cd contract-sentinel
pip install -e ".[dev]"
```

No Python on the machine? Use the Docker image (see [Use it from any language](#use-it-from-any-language)).

## The 5-minute tour: run the demo

```bash
python examples/demo/run_demo.py
```

The demo is the working model of the whole kit. Two services take part:

- **web-shop** (the consumer) uses a small `ProductClient` to read and create products.
- **product-service** (the provider) has two releases. **v1** is in production. **v2**
  renames `price` to `unit_price` and starts selling in JPY, a currency web-shop does not
  accept. That is a breaking change.

The script runs ten steps. Each one asserts the outcome it expects and prints what
happened. It exits `0` only if all ten happened.

| # | Step | Expected outcome |
|---|------|------------------|
| 1 | Lint the consumer contract | clean |
| 2 | Run web-shop's tests against the ContractSentinel mock | pass, and every interaction was used |
| 3 | Publish the contract `web-shop 1.0.0` to the broker | published |
| 4 | Verify the real product-service v1, with the state and message hooks | **PASS**, result recorded |
| 5 | Deploy v1 to production; `can-i-deploy web-shop 1.0.0 --to production` | **YES** |
| 6 | Contract vs the v1 OpenAPI; v1 OpenAPI vs the running v1 | compatible, no drift |
| 7 | Verify product-service v2; `can-i-deploy product-service 2.0.0 --to production` | **FAIL** on `$.body.price`; **NO**, naming web-shop |
| 8 | The v1 OpenAPI vs the running v2 | drift found |
| 9 | `diff` v1 → v2 with the contract | breaking changes that block web-shop |
| 10 | Export the contract to Pact | warnings list what Pact cannot express |

A shortened run:

```text
ContractSentinel demo: web-shop (consumer) ↔ product-service (provider)
========================================================================

[1/10] Lint the consumer contract
       ✔ contract is clean: 4 HTTP interactions, 1 message, 3 provider states  (0.0s)
...
[4/10] Provider v1: verify the real service against the contract
       ✔ PASS: 5/5 interactions verified against product-service v1 (with state and message hooks)  (0.1s)
...
[7/10] Provider v2 renames price → unit_price and adds JPY: verify it
       ✔ FAIL as expected: 3/5 interactions broken by v2, and can-i-deploy blocks the release  (0.0s)
         ✘ get-product                  http          2 ms
           get-product: $.body.price: required field is missing (expected number >= 0)
           list-products-by-category: $.body.items[2].currency: value is not one of the allowed values (expected one of ["EUR", "USD", "GBP"], got JPY)
           create-product: $.status: status code differs (expected 201, got 422)
         can-i-deploy product-service 2.0.0 --to production → NO
           ✘ web-shop 1.0.0 → product-service 2.0.0: verification of this contract by product-service 2.0.0 failed
...
========================================================================
✔ All 10 expected outcomes happened. Exit code 0.  [1.0s]
```

Then do the same by hand with the CLI:

```bash
C=examples/demo/contracts/web-shop--product-service.yaml
python examples/demo/product_service.py --variant v1 --port 8001 &      # the provider

contractsentinel lint $C
contractsentinel verify $C --base-url http://127.0.0.1:8001 \
  --state-url http://127.0.0.1:8001/_contract/state \
  --message-url http://127.0.0.1:8001/_contract/messages --junit reports/verify.xml
contractsentinel openapi check $C examples/demo/openapi/product-service.v1.yaml
contractsentinel diff examples/demo/openapi/product-service.v1.yaml \
  examples/demo/openapi/product-service.v2.yaml --contracts $C        # exit 1: blocks web-shop
```

What each file in the demo does is described in [examples/README.md](examples/README.md).

## A contract in 30 seconds

```yaml
# yaml-language-server: $schema=contract.schema.json
contractsentinel: 1
consumer: web-shop
provider: product-service
interactions:
  - id: get-product
    given:
      - state: product exists          # set up through the provider's state hook
        params: {id: 10}
    request:
      method: GET
      path: {$regex: "^/products/[0-9]+$", $example: /products/10}
      headers: {Accept: application/json}
    response:
      status: 200
      body:
        id: {$type: integer, $example: 10}
        price: {$type: number, $min: 0, $example: 24.99}
        currency: {$enum: [EUR, USD, GBP], $example: EUR}
        discount: {$type: number, $optional: true, $nullable: true}
        created_at: {$format: date-time, $example: "2026-01-15T09:30:00Z"}
```

List only the fields the consumer reads. The provider stays free to change everything
else. The full matcher reference is in [docs/contract-format.md](docs/contract-format.md).

## The broker: pending contracts, web page and webhooks

**Pending contracts.** A new or changed consumer contract should not turn a provider's build
red before the provider team has had a chance to support it:

```bash
contractsentinel verify --provider product-service --broker "$BROKER" --base-url "$BASE_URL" \
  --provider-version "$SHA" --publish --allow-pending
```

With `--allow-pending`, a contract that no version of the provider has ever passed is still
verified and reported as `PENDING` (`skipped` in JUnit), but it does not change the exit code.
Once a passing result is recorded with `--publish`, later failures fail the build again. A
pending contract is never treated as verified: its failure is recorded, and `can-i-deploy`
says NO. Both the CLI and the broker need a version with this feature. With an older broker,
failures simply keep failing the build.

**Web page.** `contractsentinel broker serve`, then open `http://127.0.0.1:9292/`. The read-only
page shows every consumer/provider pair, their versions, the latest results and when they were
recorded, why a verification failed, and what is deployed where. With a token, the page needs
the same `Authorization: Bearer` header as the API, which a browser does not send by itself.

**Webhooks.** `contractsentinel broker serve --webhook https://ci.example.com/hooks/contracts`
(repeatable, or `$CONTRACTSENTINEL_WEBHOOKS`, separated by spaces) sends a JSON `POST` when:

| Event | When | `data` |
|-------|------|--------|
| `contract_content_changed` | a contract is published with content that differs from the consumer's last one on that branch | consumer, provider, version, branch, content_hash, created_at |
| `verification_recorded` | a verification result is recorded | consumer, provider, provider_version, branch, content_hash, success, created_at |

The body is `{"event", "delivery", "sent_at", "data"}`. With `$CONTRACTSENTINEL_WEBHOOK_SECRET`
set, the header `X-ContractSentinel-Signature` is `sha256=` plus the hex HMAC-SHA256 of the raw
body. Each call has a 5 second timeout and at most 3 attempts. A failing webhook is logged and
never fails a publish. Delivery is best effort: the queue is in memory, and nothing is sent when
the CLI writes to a SQLite file directly, without `broker serve`.

## Use it from any language

ContractSentinel is written in Python, but nothing about your services has to be. Everything
it does goes through the CLI and plain HTTP.

- **CLI or Docker.** `pip install contract-sentinel`, or run the published image
  (amd64 and arm64, so Apple Silicon Macs work too) with no Python at all:

  ```bash
  docker run --rm -v "$PWD:/work" ghcr.io/poojakurbetti/contract-sentinel lint contracts/
  docker run --rm -v "$PWD:/work" --network host ghcr.io/poojakurbetti/contract-sentinel \
    verify contracts/web-shop.yaml --base-url http://localhost:8080 --state-url http://localhost:8080/_contract/state
  ```

  Pin a version in CI (`ghcr.io/poojakurbetti/contract-sentinel:0.1.0`), or build it
  yourself with `docker build -t contractsentinel .`.

- **Consumer tests in any language** run against the HTTP mock:
  `contractsentinel mock contract.yaml --port 8080` (add `--host 0.0.0.0` inside Docker and
  `--cors` for browser tests). Or let ContractSentinel start the mock, run your test command
  and fail if an interaction was never used:

  ```bash
  contractsentinel mock contract.yaml --port 0 --run "npm test"   # your tests read $CONTRACTSENTINEL_MOCK_URL
  ```

  The mock's admin API (`GET /__contractsentinel/report`, `POST /__contractsentinel/state`,
  `POST /__contractsentinel/reset`, `GET /__contractsentinel/health`) is plain JSON.
- **Providers in any language** expose two small test-only endpoints:
  `POST /_contract/state` (`{"action": "setup" | "teardown", "state", "params"}`) and, for
  messages, `POST /_contract/messages` (returns `{"payload", "metadata"}`).
- **Editor support in any language:** `contractsentinel schema --out contract.schema.json`,
  then add `# yaml-language-server: $schema=contract.schema.json` at the top of a contract.
  VS Code (with the YAML extension) and JetBrains IDEs give autocomplete and validation.

[examples/polyglot/](examples/polyglot/README.md) has a JavaScript consumer, and Node.js
and Go providers, all tested with the same contract and no ContractSentinel library.

## CLI reference

Every command uses the same exit codes: **0** success, **1** a check failed, **2** usage
or input error (bad contract, missing file, unreachable broker).

| Command | What it does |
|---------|--------------|
| `contractsentinel lint CONTRACT...` | YAML syntax, JSON Schema structure (typos get a "did you mean") and semantic checks |
| `contractsentinel mock CONTRACT... [--port 8080] [--host H] [--cors] [--run CMD]` | Serve a mock provider; with `--run`, run your tests and fail on unused interactions or unmatched calls |
| `contractsentinel verify (CONTRACT \| --provider NAME --broker TARGET) --base-url URL [--state-url URL] [--message-url URL] [--header 'K: V']... [--strict] [--provider-version V --branch B --publish] [--allow-pending] [--format text\|json\|markdown] [--junit FILE]` | Verify a running provider |
| `contractsentinel record --upstream URL --consumer C --provider P --out FILE [--port 9000] [--run CMD]` | Recording proxy: build a contract from live traffic |
| `contractsentinel record --har FILE --consumer C --provider P --out FILE [--base-url URL]` | Build a contract from a HAR file (browser dev tools, proxies) |
| `contractsentinel openapi check CONTRACT SPEC [--format ...] [--junit FILE]` | Is the contract compatible with the provider's OpenAPI? |
| `contractsentinel openapi drift SPEC --base-url URL [--header ...] [--include-unsafe] [--format ...] [--junit FILE]` | Does the running provider still match its OpenAPI? |
| `contractsentinel openapi generate SPEC --consumer C --provider P [--operation ID]... --out FILE` | Starter contract from OpenAPI |
| `contractsentinel diff OLD_SPEC NEW_SPEC [--contracts PATH]... [--provider NAME --broker TARGET] [--fail-on-breaking] [--format ...]` | Classify changes; exit 1 when a breaking change affects a consumer |
| `contractsentinel broker serve [--db FILE] [--host 127.0.0.1] [--port 9292] [--token T] [--webhook URL]...` | Run the broker over HTTP |
| `contractsentinel publish CONTRACT --version V [--branch B] [--broker TARGET]` | Publish a consumer contract version |
| `contractsentinel publish-spec SPEC --provider P --version V [--branch B] [--broker TARGET]` | Publish a provider's OpenAPI (bi-directional) |
| `contractsentinel record-deployment PACTICIPANT VERSION ENVIRONMENT [--broker TARGET]` | Record what runs where |
| `contractsentinel can-i-deploy PACTICIPANT VERSION --to ENVIRONMENT [--broker TARGET] [--format ...]` | The deployment gate |
| `contractsentinel pact import PACT_FILE --out FILE` / `pact export CONTRACT --out FILE [--pact-version 2.0.0\|3.0.0]` | Move between Pact and ContractSentinel |
| `contractsentinel doctor [--contract FILE] [--openapi SPEC] [--broker TARGET] [--base-url URL] [--state-url URL] [--message-url URL]` | Checklist of your setup, with a fix for each problem |
| `contractsentinel schema [--out FILE]` | JSON Schema of contract files |
| `contractsentinel mcp` | MCP server on stdio |

`--broker` takes an `http(s)://` URL or a SQLite file path. Without it, ContractSentinel uses
`$CONTRACTSENTINEL_BROKER`, then `.contractsentinel/broker.db`. The broker token comes from
`--token` or `$CONTRACTSENTINEL_BROKER_TOKEN`. `python -m contractsentinel` works the same as
`contractsentinel`. Set `CONTRACTSENTINEL_DEBUG=1` to see full tracebacks.

CI pipelines for consumers and providers, with the can-i-deploy gate, are in
[docs/ci.md](docs/ci.md).

## MCP server for AI assistants

`contractsentinel mcp` starts a [Model Context Protocol](https://modelcontextprotocol.io)
server on stdio. It provides these tools: `lint_contract`, `verify_provider`,
`check_openapi_compatibility`, `check_openapi_drift`, `diff_openapi`,
`generate_contract_from_openapi`, `can_i_deploy`, `import_pact`, `export_pact` and
`record_contract_from_har`. It also has the resource `contractsentinel://matchers` (the
matcher reference) and the prompt `review_contract_failure`, which turns a failed report
into a diagnosis and a fix.

Tools take file *contents* as text. Optional `*_path` arguments are read only when they
are inside `CONTRACTSENTINEL_ROOT` (default: the server's working directory).

**Claude Desktop**: add the server to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "contractsentinel": {
      "command": "contractsentinel",
      "args": ["mcp"],
      "env": { "CONTRACTSENTINEL_ROOT": "/path/to/your/project" }
    }
  }
}
```

**Claude Code**: from your project folder:

```bash
# just for you, in this project
claude mcp add --transport stdio contractsentinel -- contractsentinel mcp

# for the whole team: writes .mcp.json in the project root (commit it)
claude mcp add --transport stdio --scope project contractsentinel -- contractsentinel mcp
```

Claude Code's own options (`--transport`, `--scope`, `--env KEY=value`) go before `--`;
everything after `--` is the command that starts the server. Check it with `claude mcp list`.

**Cursor**: put the same `mcpServers` block in `.cursor/mcp.json` in the project (or
`~/.cursor/mcp.json` for every project).

With Docker instead of a local install, use `"command": "docker"` and
`"args": ["run", "-i", "--rm", "-v", "/path/to/project:/work", "ghcr.io/poojakurbetti/contract-sentinel", "mcp"]`.

## How ContractSentinel compares

Pact is the reference tool for consumer-driven contract testing. It is mature and widely
used. ContractSentinel makes different trade-offs. The table summarises them, and
[docs/pactflow-gaps.md](docs/pactflow-gaps.md) gives each point with its source.

| Topic | Pact / Pact Broker / PactFlow | ContractSentinel |
|-------|-------------------------------|---------------|
| Writing contracts | Generated by consumer unit tests through a Pact library and DSL in each language | Plain YAML/JSON. Written by hand, recorded from traffic or HAR, or generated from OpenAPI. JSON Schema for editors |
| Optional fields | No optional-field matcher, by design. Pact recommends separate interactions instead | `$optional` and `$nullable`, plus `$oneOf`, `$enum`, `$format` and ranges |
| Provider states | Callbacks in each language's verifier, or a state-change URL | One HTTP state hook for every language (or Python callables). A preflight lists missing handlers up front |
| OpenAPI | Bi-directional contract testing is a PactFlow (commercial) feature. Its docs list unsupported OpenAPI features, such as `discriminator.mapping` | Open-source bi-directional check with `discriminator.mapping`, plus a drift check against the running service and an OpenAPI diff with consumer impact |
| Broker | Pact Broker (open source, self-hosted, with a database) or PactFlow (SaaS with paid plans) | Built-in broker on one SQLite file. Optional bearer token. Can run with no server at all |
| Messages | Message pacts | Message contracts verified through an HTTP hook or Python callables |
| Switching | n/a | Imports and exports Pact v2/v3. The export reports what Pact cannot express |

**Where Pact and PactFlow are ahead today.** They have years of production use and a large
community. Their native libraries let contracts live inside unit tests in many languages.
The broker has work-in-progress pacts, and more ways to configure webhooks and pending pacts. A
plugin framework covers other protocols such as gRPC and Protobuf. PactFlow adds a hosted
service, a full web UI, team management and vendor support. ContractSentinel covers HTTP/JSON
and messages, has one read-only broker page instead of a UI, and is a young project.

## Project layout

```
src/contractsentinel/   matchers, contract, http_match, mock_server, verifier, recorder,
                     openapi, diff, pact, broker/, cli, mcp_server, schema/
examples/demo/       the working model (run_demo.py)
examples/polyglot/   JavaScript, Node.js and Go services tested with the CLI
examples/ci/         GitHub Actions pipelines
docs/                architecture, contract format, CI, Pact/PactFlow gaps
```

## Development

```bash
pip install -e ".[dev]"
ruff check src tests examples
python -m pytest --cov=contractsentinel --cov-fail-under=90
python examples/demo/run_demo.py
python examples/polyglot/run_polyglot.py     # needs Node.js 18+ and Go 1.22+
```

## License

MIT © Pooja Kurbetti
