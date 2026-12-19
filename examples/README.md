# Examples

| Folder | What it shows |
|--------|---------------|
| [`demo/`](#the-demo-the-working-model) | The working model: the whole contract-testing story in one command |
| [`polyglot/`](polyglot/README.md) | The same contract used from JavaScript, Node.js and Go, through the CLI and plain HTTP |
| [`ci/github-actions.yml`](ci/github-actions.yml) | Consumer and provider pipelines with a can-i-deploy gate (explained in [docs/ci.md](../docs/ci.md)) |

## The demo: the working model

```bash
pip install -e ".[dev]"
python examples/demo/run_demo.py        # exit code 0 = all 10 expected outcomes happened
```

### The story

**web-shop** (the consumer) shows products and creates them from its back office. It
talks to **product-service** (the provider) through `ProductClient`, and it listens for a
`product.price.changed` event.

product-service **v1** runs in production. **v2** is the next release, and it breaks
web-shop in two ways: `price` is renamed to `unit_price`, and a new product is priced in
`JPY`, a currency web-shop does not accept. The demo shows ContractSentinel catching the break
from four directions: provider verification, can-i-deploy, OpenAPI drift and OpenAPI diff.
It never deploys anything.

### Files

| File | Role |
|------|------|
| `demo/contracts/web-shop--product-service.yaml` | The consumer's contract: 4 HTTP interactions (a list with `$eachLike`, a fetch with a `$regex` path, `$optional`, `$nullable`, `$enum` and `$format`, a 404 with a provider state, a POST with a request body) and 1 message |
| `demo/web_shop/client.py` | `ProductClient` (httpx), `ProductNotFound`, and the event parser `parse_price_changed` |
| `demo/web_shop/test_client_contract.py` | The consumer's pytest tests against `MockServer`. The last test calls `assert_all_used()` |
| `demo/product_service.py` | The provider: `create_app("v1" \| "v2")`, plus the state hook `POST /_contract/state` and the message hook `POST /_contract/messages` |
| `demo/openapi/product-service.v1.yaml` | OpenAPI that describes v1 exactly |
| `demo/openapi/product-service.v2.yaml` | OpenAPI for v2 |
| `demo/run_demo.py` | Runs the ten steps against a temporary SQLite broker and asserts each outcome |

### The ten steps

| # | What happens | Expected |
|---|--------------|----------|
| 1 | `lint_file()` on the contract: YAML syntax, JSON Schema and semantic checks | no problems |
| 2 | `pytest examples/demo/web_shop` against the mock | all tests pass, every interaction used |
| 3 | Publish `web-shop 1.0.0` on branch `main` | published, content hash recorded |
| 4 | Start v1, verify with the state and message hooks, record the result | PASS (5/5) |
| 5 | Record `product-service 1.0.0` in production, ask `can-i-deploy web-shop 1.0.0 --to production` | YES |
| 6 | Contract vs the v1 OpenAPI; the v1 OpenAPI vs the running v1 | compatible; no drift |
| 7 | Start v2, verify, record the failure, ask `can-i-deploy product-service 2.0.0 --to production` | FAIL with `$.body.price` missing; NO, naming web-shop |
| 8 | The v1 OpenAPI vs the running v2 | drift found |
| 9 | `diff` v1 → v2 with the contract | breaking changes that block web-shop |
| 10 | Export the contract to Pact | warnings list what Pact cannot express (`$optional`, `$nullable`, ranges, ...) |

If an outcome does not happen, the step prints ✘ with the evidence, the remaining steps
still run, and the script exits 1.

### Run the pieces by hand

```bash
C=examples/demo/contracts/web-shop--product-service.yaml

# consumer side
python -m pytest examples/demo/web_shop
contractsentinel mock $C --port 8100                          # try: curl localhost:8100/products/10

# provider side
python examples/demo/product_service.py --variant v1 --port 8001 &
contractsentinel doctor --contract $C --base-url http://127.0.0.1:8001 \
  --state-url http://127.0.0.1:8001/_contract/state --message-url http://127.0.0.1:8001/_contract/messages
contractsentinel verify $C --base-url http://127.0.0.1:8001 \
  --state-url http://127.0.0.1:8001/_contract/state --message-url http://127.0.0.1:8001/_contract/messages

python examples/demo/product_service.py --variant v2 --port 8002 &
contractsentinel verify $C --base-url http://127.0.0.1:8002 \
  --state-url http://127.0.0.1:8002/_contract/state --message-url http://127.0.0.1:8002/_contract/messages   # exit 1

# OpenAPI
contractsentinel openapi check $C examples/demo/openapi/product-service.v1.yaml
contractsentinel openapi drift examples/demo/openapi/product-service.v1.yaml --base-url http://127.0.0.1:8002   # exit 1
contractsentinel diff examples/demo/openapi/product-service.v1.yaml examples/demo/openapi/product-service.v2.yaml --contracts $C
```
