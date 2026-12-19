// Consumer contract tests in JavaScript, using only Node's built-in test runner.
//
// Start the mock from the same contract file the Python demo uses, then run:
//   contractsentinel mock ../../demo/contracts/web-shop--product-service.yaml --port 8100
//   MOCK_URL=http://127.0.0.1:8100 node --test consumer.test.mjs
//
// The last test asks the mock which interactions were never exercised, so the
// contract and the JavaScript client cannot drift apart.
import { test, before } from "node:test";
import assert from "node:assert/strict";
import { ProductClient, ProductNotFound } from "./client.mjs";

const MOCK_URL = process.env.MOCK_URL;
if (!MOCK_URL) throw new Error("set MOCK_URL to the ContractSentinel mock server URL");
const client = new ProductClient(MOCK_URL);

before(async () => {
  const res = await fetch(`${MOCK_URL}/__contractsentinel/reset`, { method: "POST" });
  assert.ok(res.ok, "mock server reset failed");
});

test("lists lighting products", async () => {
  const items = await client.listProducts("lighting");
  assert.ok(items.length >= 1);
  assert.equal(typeof items[0].price, "number");
});

test("gets one product and computes its final price", async () => {
  const product = await client.getProduct(10);
  assert.equal(product.id, 10);
  assert.equal(typeof product.finalPrice, "number");
});

test("reports a missing product", async () => {
  await assert.rejects(client.getProduct(999), ProductNotFound);
});

test("creates a product", async () => {
  const created = await client.createProduct({ name: "Reading lamp", price: 39.5, currency: "EUR", category: "lighting" });
  assert.equal(typeof created.id, "number");
});

test("every contract interaction was exercised and nothing unexpected was called", async () => {
  const report = await (await fetch(`${MOCK_URL}/__contractsentinel/report`)).json();
  assert.deepEqual(report.unmatched, [], `calls not in the contract: ${JSON.stringify(report.unmatched)}`);
  assert.deepEqual(report.unused, [], `contract interactions the client never made: ${report.unused}`);
});
