# Polyglot example: ContractSentinel from any language

ContractSentinel runs as a CLI and talks plain HTTP, so the services under test can
be written in any language. Nothing here imports a ContractSentinel library. The
contract is the same YAML file the Python demo uses:
`examples/demo/contracts/web-shop--product-service.yaml`.

| Folder | Language | Role | How ContractSentinel is used |
|--------|----------|------|---------------------------|
| `node-consumer/` | JavaScript (Node 18+, built-in `node:test`) | consumer | tests run against `contractsentinel mock`; the last test reads `GET /__contractsentinel/report` and fails on unused or unexpected calls |
| `node-provider/` | Node.js (standard library) | provider | checked with `contractsentinel verify`; exposes the state and message hooks |
| `go-provider/` | Go (standard library) | provider | checked with `contractsentinel verify`; exposes the state and message hooks |

## Run everything

```bash
pip install -e ".[dev]"            # or use the Docker image
python examples/polyglot/run_polyglot.py
```

The script also runs a **negative control**: the Node provider started with
`BREAKING=1` renames `price` to `unit_price`, and verification must fail and
name `$.body.price`. That shows the checks aren't passing vacuously.

## Run the pieces by hand

```bash
# consumer side (JavaScript)
contractsentinel mock examples/demo/contracts/web-shop--product-service.yaml --port 8100
MOCK_URL=http://127.0.0.1:8100 node --test examples/polyglot/node-consumer/consumer.test.mjs

# provider side (Node.js or Go)
PORT=8101 node examples/polyglot/node-provider/server.js
(cd examples/polyglot/go-provider && PORT=8102 go run .)
contractsentinel verify examples/demo/contracts/web-shop--product-service.yaml \
  --base-url http://127.0.0.1:8101 \
  --state-url http://127.0.0.1:8101/_contract/state \
  --message-url http://127.0.0.1:8101/_contract/messages
```

## The two hooks a provider exposes (test environments only)

**Provider states.** `POST /_contract/state` receives
`{"action": "setup" | "teardown", "state": "product exists", "params": {"id": 10}, "consumer": "...", "provider": "..."}`.
Put the service into that state and answer with any 2xx.

**Messages.** `POST /_contract/messages` receives
`{"id": "product-price-changed", "description": "...", "channel": "...", "states": [...]}`.
Answer `200` with `{"payload": {...}, "metadata": {...}}`, built by the same code
that publishes the real event.

Both hooks are a few lines in Express, Spring, ASP.NET, Gin or Rails. See
`node-provider/server.js` and `go-provider/main.go`.
