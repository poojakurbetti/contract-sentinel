# ContractSentinel in CI

This page shows how to wire ContractSentinel into a consumer pipeline and a provider
pipeline, with `can-i-deploy` as the gate before every deployment. A ready-to-copy GitHub
Actions file is in [examples/ci/github-actions.yml](../examples/ci/github-actions.yml).
The same commands work in GitLab CI, Jenkins, Azure DevOps or any shell.

## The rules CI can rely on

- **Exit codes:** `0` success; `1` a check failed (verification, compatibility, drift, a
  blocking diff, can't deploy, unused mock interactions, lint or doctor problems); `2` usage
  or input error (bad contract, missing file, unreachable broker).
- **Reports:** `--junit FILE` (verify, openapi check, openapi drift) writes JUnit XML for
  test dashboards. `--format markdown` is ready for pull-request comments and
  `$GITHUB_STEP_SUMMARY`. `--format json` is for scripts.
- **Versions:** use the commit SHA as the version (`$GITHUB_SHA`, `$CI_COMMIT_SHA`) and the
  branch name as `--branch`.
- **Broker:** set `CONTRACTSENTINEL_BROKER` (a URL, or a SQLite file path) and, for a URL with
  a token, `CONTRACTSENTINEL_BROKER_TOKEN`. Every command reads them.
- **No Python on the runner?** Use the Docker image:
  `docker run --rm -v "$PWD:/work" -e CONTRACTSENTINEL_BROKER -e CONTRACTSENTINEL_BROKER_TOKEN contractsentinel <command>`.

## Where the broker lives

| Setup | Broker | How |
|-------|--------|-----|
| Several repositories | One HTTP broker both pipelines can reach | `contractsentinel broker serve --host 0.0.0.0 --db /data/broker.db --token "$TOKEN"` on a small VM or container. Keep `/data` on a volume and back it up (it's one SQLite file) |
| One repository (monorepo), or trying it out | A SQLite file | `--broker .contractsentinel/broker.db`. No server. Keep the file on a persistent volume or a cache your jobs share. Concurrent writers on a network share are not supported |

Always set a token on a broker that other machines can reach. `broker serve` warns when
it listens on a non-local address without one.

## Consumer pipeline

```bash
# 1. The contract is valid (YAML syntax, schema, matchers, examples)
contractsentinel lint contracts/

# 2. The consumer's tests pass against the mock, and every interaction is used.
#    Python: MockServer in pytest (see examples/demo/web_shop/test_client_contract.py).
#    Any language: let ContractSentinel start the mock and run your test command.
contractsentinel mock contracts/web-shop--product-service.yaml --port 0 --run "npm test"

# 3. Publish this version of the contract
contractsentinel publish contracts/web-shop--product-service.yaml --version "$SHA" --branch "$BRANCH"

# 4. Gate: is the provider version running in production compatible with this contract?
contractsentinel can-i-deploy web-shop "$SHA" --to production

# 5. After a successful deployment
contractsentinel record-deployment web-shop "$SHA" production
```

`can-i-deploy` for a consumer says **yes** when, for each provider it has a contract with:

- that provider is not deployed in the environment yet, or
- the provider version deployed there has **verified this exact contract** (same content
  hash), or
- that provider version published an OpenAPI document, and the contract's HTTP interactions
  are compatible with it (bi-directional). Messages always need a real verification.

## Provider pipeline

Start the provider in test mode, with the state hook (`POST /_contract/state`) and the
message hook (`POST /_contract/messages`) enabled. Then:

```bash
# 0. The setup is right (provider reachable, hooks answer, broker reachable)
contractsentinel doctor --base-url "$BASE_URL" --state-url "$BASE_URL/_contract/state" --broker "$CONTRACTSENTINEL_BROKER"

# 1. On pull requests: who would this OpenAPI change break?
git show "origin/main:openapi.yaml" > /tmp/openapi.base.yaml
contractsentinel diff /tmp/openapi.base.yaml openapi.yaml --provider product-service

# 2. Verify every consumer contract the broker selects (latest on main, plus versions
#    deployed anywhere), and record the results
contractsentinel verify --provider product-service \
  --base-url "$BASE_URL" \
  --state-url "$BASE_URL/_contract/state" \
  --message-url "$BASE_URL/_contract/messages" \
  --provider-version "$SHA" --branch "$BRANCH" --publish \
  --junit reports/contracts.xml

# 3. The OpenAPI document still describes the running service
contractsentinel openapi drift openapi.yaml --base-url "$BASE_URL" --junit reports/drift.xml

# 4. Publish the OpenAPI, so consumers can use the bi-directional check
contractsentinel publish-spec openapi.yaml --provider product-service --version "$SHA" --branch "$BRANCH"

# 5. Gate, deploy, record
contractsentinel can-i-deploy product-service "$SHA" --to production
contractsentinel record-deployment product-service "$SHA" production
```

`can-i-deploy` for a provider says **yes** only when, for every consumer version deployed
in the environment, this provider version has successfully verified that consumer's
contract. A failed verification names the consumer:

```text
can-i-deploy product-service 2.0.0 to production: NO
  FAIL web-shop 1.0.0 -> product-service 2.0.0: verification of this contract by product-service 2.0.0 failed
```

Use `--consumer-branch` (repeatable) to also verify contracts from other consumer branches.
Verify a single contract file with `contractsentinel verify CONTRACT --base-url ...`.

### Tips for providers

- **New consumer contracts:** add `--allow-pending` so that a contract this provider has never
  passed is reported without failing the build. A provider that is not running still fails it. Record deployments too: the contract versions
  that are deployed are always verified, so a changed contract cannot hide a break in the old one.
- **Verify when a contract changes:** `broker serve --webhook URL` calls your CI or a small relay
  when a consumer publishes changed content (see the [README](../README.md#the-broker-pending-contracts-web-page-and-webhooks)).
- **Authentication:** `--header 'Authorization: Bearer test-token'` is added to every
  request. Reports redact sensitive headers.
- **Strictness:** `--strict` fails on response fields the contract doesn't list. Use it
  only when consumers need it. The default lets providers add fields freely.
- **Slow environments:** `--timeout 30`.
- **Diagnosis:** the preflight lists every missing state handler before the run. Each
  mismatch gives the JSON path, the expected and actual values, and the rule that failed.

## Without a broker: the single-repository flow

For a monorepo, or to try things out, keep everything local:

```bash
contractsentinel openapi check contracts/web-shop.yaml openapi.yaml --junit reports/compat.xml
contractsentinel verify contracts/ --base-url "$BASE_URL" --state-url "$BASE_URL/_contract/state" --junit reports/verify.xml
contractsentinel diff openapi.base.yaml openapi.yaml --contracts contracts/
```

## Other CI systems

**GitLab CI**

```yaml
contracts:
  image: python:3.12-slim
  script:
    - pip install contract-sentinel
    - contractsentinel verify --provider product-service --base-url "$BASE_URL" --state-url "$BASE_URL/_contract/state"
      --provider-version "$CI_COMMIT_SHA" --branch "$CI_COMMIT_REF_NAME" --publish --junit reports/contracts.xml
  artifacts:
    when: always
    reports:
      junit: reports/*.xml
```

**Jenkins:** run the same commands in an `sh` step and publish `reports/*.xml` with the
JUnit plugin. A non-zero exit code fails the stage.

## AI review in pull requests

`contractsentinel verify ... --format json > report.json` produces a report an assistant can
read. With the MCP server (`contractsentinel mcp`), the `review_contract_failure` prompt
explains each failure and says whether the provider, the contract or the test setup
should change.
