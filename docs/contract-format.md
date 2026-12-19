# Contract format and matcher reference

A ContractSentinel contract is a YAML or JSON file. It describes what one **consumer**
needs from one **provider**: HTTP interactions (a request and the response the consumer
expects) and asynchronous messages. The same file drives the consumer's mock, the
provider's verification, the OpenAPI checks and the broker.

- [File structure](#file-structure)
- [Specs and matchers](#specs-and-matchers)
- [Reusing specs: `$ref` and `definitions`](#reusing-specs-ref-and-definitions)
- [Matcher reference](#matcher-reference)
- [How examples are used](#how-examples-are-used)
- [Provider states and the state hook](#provider-states-and-the-state-hook)
- [Messages and the message hook](#messages-and-the-message-hook)
- [The mock server](#the-mock-server)
- [Recording contracts](#recording-contracts)
- [Editor support and validation](#editor-support-and-validation)
- [Pact mapping](#pact-mapping)

## File structure

```yaml
# yaml-language-server: $schema=contract.schema.json
contractsentinel: 1                  # format version (optional, defaults to 1)
consumer: web-shop                # required
provider: product-service         # required
metadata:                         # optional, free-form; not part of the content hash
  owner: web-shop team

interactions:                     # HTTP interactions
  - id: get-product               # unique in the file; defaults to a slug of the description
    description: fetch one product
    given:                        # provider states, in order (optional)
      - state: product exists
        params: {id: 10}
      - another state without params
    request:
      method: GET                 # GET POST PUT PATCH DELETE HEAD OPTIONS (default GET)
      path: /products/10          # a literal, or a matcher with $regex and $example
      query:                      # each value is a string, a matcher, or a list (repeated parameter)
        category: lighting
      headers:                    # names are case-insensitive; only listed headers are checked
        Accept: application/json
      body: ...                   # a spec; omit it to make no claim about the body
    response:
      status: 200                 # required
      headers:
        Content-Type: application/json
      body: ...                   # a spec
    strict: false                 # optional: true fails on response fields the contract does not list

messages:                         # asynchronous messages (events)
  - id: product-price-changed
    description: a product's price changed
    channel: product.price.changed  # topic / queue / routing key (informational)
    given: []                     # optional provider states
    payload: ...                  # a spec (required)
    metadata:                     # a spec for message headers/attributes (optional)
      contentType: application/json
```

Unknown keys are rejected with a hint, so a typo such as `methd` never passes silently:

```text
interaction 'get-product' request: unknown key 'methd' (did you mean 'method'?)
```

**Content hash.** `Contract.content_hash()` hashes everything except `metadata`. The
broker keys verifications by this hash, so publishing an unchanged contract under a new
consumer version needs no new provider verification.

## Specs and matchers

Every body, header, query value, payload and metadata value is a **spec**. A spec is one of:

| Spec | Example | Meaning |
|------|---------|---------|
| Literal scalar | `200`, `"EUR"`, `true` | Exact value. `true` never equals `1`, and `1` equals `1.0` |
| Plain object | `{id: ..., name: ...}` | Each listed field is a spec and must be present unless its spec is `$optional`. **Extra fields are allowed** (the provider may add fields), unless `strict` is on |
| Literal list | `[1, 2]` | Exactly these items, position by position |
| Matcher | `{$type: integer, $min: 0}` | A mapping whose keys **all** start with `$` |

A mapping that mixes `$` keys with plain fields is a lint error. To put `$optional`,
`$nullable` or `$strict` on an object, use `$fields`:

```yaml
shipping:
  $optional: true
  $nullable: true
  $fields:
    street: {$type: string, $example: Main St 1}
    city: {$type: string, $example: Berlin}
```

### JSON keys that start with `$`

Some JSON documents have real keys that start with `$`, such as `$schema`, `$ref` or
`$id`. Written as a plain object, they would look like matcher keys. Put such an object
under `$fields`: **keys directly under `$fields` are always field names**, never matchers.

```yaml
response:
  body:
    $fields:
      $schema: {$type: string, $format: uri, $example: "https://example.com/product.json"}
      $ref: {$type: string, $example: "#/definitions/Product"}
      id: {$type: integer, $example: 10}
```

That spec requires the fields `$schema`, `$ref` and `id`. Mismatches print such keys
quoted: `$["$schema"]: required field is missing`. Recorded contracts do this
automatically.

## Reusing specs: `$ref` and `definitions`

Specs that several interactions or contracts share can live in one place. A `$ref`
can go anywhere a spec, a request, a response, an interaction or a message goes:

```yaml
contractsentinel: 1
consumer: web-shop
provider: product-service
definitions:                                  # only reachable through $ref
  NotFound:
    error: {$type: string, $example: not found}
interactions:
  - id: get-product
    request: {method: GET, path: /products/10}
    response:
      status: 200
      body: {$ref: "../schemas/product.yaml"}                      # a whole file
  - id: get-missing-product
    request: {method: GET, path: /products/999}
    response:
      status: 404
      body: {$ref: "#/definitions/NotFound"}                       # this file
  - id: list-products
    request: {method: GET, path: /products}
    response:
      status: 200
      body:
        items: {$eachLike: {$ref: "../schemas/product.yaml"}}
        currency: {$ref: "../schemas/money.yaml#/definitions/Currency", $optional: true}
```

- **Forms:** `#/definitions/Name` (this file), `other.yaml` (a whole file) and
  `other.yaml#/definitions/Name` (a JSON pointer into another file). Paths are relative
  to the file that contains the `$ref`, so shared files can reference each other.
- **Extra keys next to a `$ref`** are merged into what it points at: `$optional`,
  `$nullable` and the other `$` keys for specs. For an interaction template, plain keys
  such as `id` and `description` override the template's.
- **Loading bundles the contract:** every reference is inlined when the file is loaded.
  The broker stores a self-contained contract, and the content hash changes whenever a
  referenced file changes, so a provider re-verifies exactly when it should.
- **Safe by default:** circular references, missing files and pointers that point at
  nothing are errors with the full chain in the message. Remote `http(s)://` references
  are refused, so a contract can't change because a web page did. The MCP server only
  follows references inside `CONTRACTSENTINEL_ROOT`.
- **Shared files** that hold only `definitions` (no `consumer`/`provider`) can sit in the
  contracts folder. `lint`, `verify` and `mock` skip them when given a directory.
- **Literal data is never followed:** a `$ref` key under `$fields` (a real JSON key) and
  `$ref` text inside `$equals`, `$like` or `$example` stay exactly as written.

OpenAPI documents split across files (`$ref: schemas/product.yaml` or
`common.yaml#/components/schemas/Money`) are bundled the same way whenever a spec is
loaded from its file path, by every `openapi` command, `diff` and `publish-spec`.

## Matcher reference

| Key | Applies to | Meaning | Example |
|-----|------------|---------|---------|
| `$type` | any | `string`, `integer`, `number`, `boolean`, `object`, `array`, `null` or `any`. `number` accepts integers | `{$type: integer}` |
| `$example` | any | Example value, used by the mock and the verifier. Lint checks it satisfies the other rules | `{$type: string, $example: Desk lamp}` |
| `$regex` | string | Full-match regular expression (Python syntax). Always add an `$example` | `{$regex: "^[A-Z]{4}-\\d{4}$", $example: LIGH-0010}` |
| `$enum` | any | The value is one of the listed values | `{$enum: [EUR, USD, GBP], $example: EUR}` |
| `$format` | string | `uuid`, `date-time`, `date`, `time`, `email`, `uri`, `ipv4`, `ipv6` | `{$format: date-time, $example: "2026-01-15T09:30:00Z"}` |
| `$min`, `$max` | number | Inclusive numeric bounds | `{$type: number, $min: 0}` |
| `$minLength`, `$maxLength` | string | String length bounds | `{$type: string, $minLength: 1}` |
| `$optional` | object field | The field may be absent. If present, it must match | `{$type: string, $optional: true}` |
| `$nullable` | any | The value may be `null` | `{$type: number, $nullable: true}` |
| `$eachLike` | array | Every item matches this spec. **At least one item** is required unless `$minItems` says otherwise | `{$eachLike: {id: {$type: integer}}}` |
| `$minItems`, `$maxItems` | array | Array length bounds | `{$eachLike: {$type: string}, $minItems: 0}` |
| `$oneOf` | any | The value matches at least one of the listed specs | `{$oneOf: [{$type: string}, {$type: integer}]}` |
| `$like` | any | Matched by *type*, recursively, using the value as a template (like Pact's `like`) | `{$like: {id: 1, tags: [a]}}` |
| `$fields` | object | Object spec, when the object itself needs other matcher keys, or when its JSON keys start with `$` (keys under `$fields` are always literal field names) | see above |
| `$strict` | object | Fail on fields the spec does not list | `{$fields: {...}, $strict: true}` |
| `$equals` | any | Exact value, for literals that would look like a matcher | `{$equals: {"$ref": "x"}}` |
| `$description` | any | Free text. Ignored by matching | |

**Type inference.** Without `$type`, the type is inferred: `$regex`, `$format`,
`$minLength` and `$maxLength` mean string. `$eachLike`, `$minItems` and `$maxItems` mean
array. `$fields` means object. `$min` and `$max` mean number. A lone `$example` means
"same type as the example".

**`$optional` versus `$nullable`.** `$optional` is about the *key*: it may be missing.
`$nullable` is about the *value*: it may be `null`. They combine. Only mark a field
optional if the consumer really copes without it. ContractSentinel cannot prove that a
provider ever sends an optional field. That is the trade-off Pact avoids by having no
optional matcher (see [pactflow-gaps.md](pactflow-gaps.md)).

**Strict mode.** By default a response may contain fields the contract does not list
(Postel's law). Turn it on with `--strict` on `verify`, with `strict: true` on one
interaction, or with `$strict: true` on one object.

### Mismatch messages

Every failure names the JSON path, the problem, what was expected, what was found and
the rule that failed:

```text
$.body.price: required field is missing (expected number >= 0)
$.body.items[2].currency: value is not one of the allowed values (expected one of ["EUR", "USD", "GBP"], got JPY)
$.status: status code differs (expected 201, got 422)
```

## How examples are used

- The **mock** answers with `example_of(response.body)`. Optional fields are included only
  when they have an `$example`, so the consumer is tested both with and without them.
- The **verifier** builds each request from the examples: `request.path` (its `$example`
  for a regex path), query, headers (plus any `--header`) and body. The body is sent as
  JSON unless a text content type is declared.
- **OpenAPI checks** validate the examples against the provider's schemas.
- **Lint** fails when an example breaks its own rules, for example `{$type: integer, $example: "ten"}`.

## Provider states and the state hook

`given` lists the states the provider must be in before the interaction runs. For each
interaction the verifier:

1. calls **setup** for each state, in order;
2. sends the request and matches the response;
3. calls **teardown** once per state, in reverse order.

**HTTP state hook (any language).** Pass `--state-url`. The verifier sends:

```http
POST /_contract/state
Content-Type: application/json

{"action": "setup", "state": "product exists", "params": {"id": 10},
 "consumer": "web-shop", "provider": "product-service"}
```

Any 2xx response is success. A failed setup makes that interaction an error that names
the state. Expose the hook only in test environments.

**Python callables.** `ProviderVerifier(..., state_handlers={"product exists": fn},
teardown=fn)` calls `fn(params)` instead.

**Preflight.** Before anything runs, `verify` (and `contractsentinel doctor`) list every
state that has no handler and every message without a source. You see them all at once,
not one failure at a time.

## Messages and the message hook

A message interaction describes an event the provider publishes. The verifier asks the
provider to produce it, then matches the payload at `$.payload` and the metadata at
`$.metadata`.

**HTTP message hook (any language).** Pass `--message-url`:

```http
POST /_contract/messages
{"id": "product-price-changed", "description": "...", "channel": "product.price.changed",
 "states": [{"state": "...", "params": {}}]}
```

Answer `200` with `{"payload": {...}, "metadata": {...}}`. Build the payload with the
same code that publishes the real event, so the contract checks real code.

**Python callables.** `message_handlers={"product-price-changed": fn}`, where `fn()`
returns the payload or a `(payload, metadata)` tuple.

On the consumer side, test the message handler with `example_of(contract.message(id).payload)`.
See `examples/demo/web_shop/test_client_contract.py`.

## The mock server

`contractsentinel mock CONTRACT` (or `MockServer(contract)` in Python) serves every
interaction:

- A request matches when method, path, the query parameters it lists (and no others), the
  headers it lists and the body all match.
- When several interactions match, the one whose `given` states are all active wins.
  Otherwise the first in file order wins. Set active states with
  `POST /__contractsentinel/state {"states": [...]}` or the header
  `X-ContractSentinel-State: state one; state two`.
- A request that matches nothing gets **HTTP 500** with the closest interaction and its
  mismatches, and is recorded as *unmatched*.
- `GET /__contractsentinel/report` lists used and unused interactions and unmatched calls.
  `MockServer.assert_all_used()` and `contractsentinel mock --run CMD` fail when an
  interaction was never used or a call matched nothing. A contract that promises more than
  the consumer uses fails too.
- Also available: `GET /__contractsentinel/health`, `POST /__contractsentinel/reset` and
  `GET /__contractsentinel/interactions`. Add `--cors` for browser tests.

## Recording contracts

`contractsentinel record` writes a starter contract from real traffic. It takes either a
recording proxy (`--upstream URL`) or a HAR file (`--har FILE`) exported from browser
developer tools or a proxy:

- Requests are grouped by method, path template and status. Numeric path segments become
  `\d+` and UUID segments become a UUID pattern, so `/products/10` becomes
  `{$regex: "^/products/\\d+$", $example: /products/10}`.
- Bodies are inferred from **every** sample. A field missing in some responses becomes
  `$optional`. An observed `null` makes a field `$nullable`. Strings that are always
  UUIDs, date-times, dates, emails or URIs get a `$format`.
- Only `Content-Type` is kept from response headers, and only `Content-Type` and
  `Accept` from request headers.
- **Different answers on one path pattern stay apart.** If `/products/{id}` answered both
  200 and 404, the main success case keeps the pattern and the other cases get the exact
  paths that produced them (`/products/999` → 404). They are listed first, and the mock
  prefers exact paths, so it answers each case the way the provider did.
- **Provider states from the consumer.** Send `X-ContractSentinel-State: product does not
  exist` (several states separated by `;`) with a request while recording. It becomes
  the interaction's `given`, and the proxy never forwards it to the real service. HAR
  files are read the same way. Use it when the *same* path answers differently depending
  on data. The recorder warns about such paths when no state header explains them.

Review the result and **delete the fields the consumer does not read**. A recorded
contract describes what the provider sends today, not what the consumer needs.

`contractsentinel openapi generate SPEC` does the same from an OpenAPI document.

## Editor support and validation

```bash
contractsentinel schema --out contract.schema.json
```

Add this line at the top of each contract:

```yaml
# yaml-language-server: $schema=contract.schema.json
```

VS Code (with the Red Hat YAML extension) and JetBrains IDEs then give autocomplete,
hover help and live validation, whatever language your service is written in.
`contractsentinel lint` runs the same JSON Schema check, plus the semantic checks above.

## Pact mapping

`contractsentinel pact import` and `pact export` convert between formats:

| ContractSentinel | Pact |
|---------------|------|
| `$like`, `$type` | `type` matcher |
| `$eachLike` + `$minItems` / `$maxItems` | `type` with `min` / `max` |
| `$regex` | `regex` |
| `$type: integer` / `number` | `integer` / `decimal` / `number` |
| literal | `equality` |
| provider states with params | `providerStates` (v3) / `providerState` (v2) |
| messages | v3 `messages` |

Pact has no equivalent for `$optional`, `$nullable`, `$oneOf`, `$min` / `$max`,
`$minLength` / `$maxLength`, or a `$format` without a regex. `$enum` is approximated with
a regex. The export keeps the example value and prints one warning per path, so you can
see exactly what a Pact verification would no longer check.
