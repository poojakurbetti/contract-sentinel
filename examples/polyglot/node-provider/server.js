// product-service written in Node.js (standard library only, no npm packages).
//
// It shows that ContractSentinel verifies providers written in any language: the
// verifier only speaks HTTP, and provider states / messages use two plain HTTP
// hooks that any web framework can expose.
//
//   PORT=8101 node server.js
//   contractsentinel verify ../../demo/contracts/web-shop--product-service.yaml \
//     --base-url http://127.0.0.1:8101 \
//     --state-url http://127.0.0.1:8101/_contract/state \
//     --message-url http://127.0.0.1:8101/_contract/messages
"use strict";

const http = require("node:http");

const SEED = [
  { id: 10, name: "Desk lamp", price: 24.99, currency: "EUR", category: "lighting",
    tags: ["home", "office"], discount: null, description: "Adjustable LED desk lamp",
    created_at: "2026-01-15T09:30:00Z" },
  { id: 11, name: "Floor lamp", price: 89.0, currency: "EUR", category: "lighting",
    tags: ["home"], discount: 10.0, created_at: "2026-02-02T14:00:00Z" },
  { id: 12, name: "Oak desk", price: 349.0, currency: "USD", category: "furniture",
    tags: [], discount: null, created_at: "2026-02-20T08:15:00Z" },
];
const CURRENCIES = ["EUR", "USD", "GBP"];
// BREAKING=1 simulates a bad release (price renamed to unit_price), used as a
// negative control: verification must FAIL against it.
const BREAKING = process.env.BREAKING === "1";
const render = (p) => {
  if (!BREAKING) return p;
  const { price, ...rest } = p;
  return { ...rest, unit_price: price };
};

let products = new Map();
function reset() {
  products = new Map(SEED.map((p) => [p.id, structuredClone(p)]));
}
reset();

const now = () => new Date().toISOString().replace(/\.\d{3}Z$/, "Z");

// Provider states named in consumer contracts. Each one puts the service into
// the situation the consumer's interaction expects.
const STATES = {
  "products exist": ({ category = "lighting" }) => {
    if (![...products.values()].some((p) => p.category === category)) {
      createProduct({ name: "Sample product", price: 10, currency: "EUR", category });
    }
  },
  "product exists": ({ id = 10 }) => {
    if (!products.has(Number(id))) products.set(Number(id), { ...structuredClone(SEED[0]), id: Number(id) });
  },
  "product does not exist": ({ id = 999 }) => {
    products.delete(Number(id));
  },
};

function createProduct({ name, price, currency, category }) {
  const id = Math.max(99, ...products.keys()) + 1;
  const product = { id, name, price, currency, category, tags: [], discount: null, created_at: now() };
  products.set(id, product);
  return product;
}

function send(res, status, body, headers = {}) {
  const text = JSON.stringify(body);
  res.writeHead(status, { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(text), ...headers });
  res.end(text);
}

function readJson(req) {
  return new Promise((resolve) => {
    let raw = "";
    req.on("data", (chunk) => (raw += chunk));
    req.on("end", () => {
      try {
        resolve(raw ? JSON.parse(raw) : {});
      } catch {
        resolve(undefined);
      }
    });
  });
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, "http://localhost");
  const path = url.pathname;

  if (req.method === "GET" && path === "/products") {
    const category = url.searchParams.get("category");
    const items = [...products.values()]
      .filter((p) => !category || p.category === category)
      .sort((a, b) => a.id - b.id);
    return send(res, 200, { items: items.map(render), total: items.length });
  }

  const match = path.match(/^\/products\/(\d+)$/);
  if (req.method === "GET" && match) {
    const product = products.get(Number(match[1]));
    return product ? send(res, 200, render(product)) : send(res, 404, { error: `product ${match[1]} not found` });
  }

  if (req.method === "POST" && path === "/products") {
    const body = await readJson(req);
    const problems = [];
    if (!body || typeof body !== "object") problems.push("body must be a JSON object");
    else {
      if (typeof body.name !== "string" || !body.name) problems.push("name: required");
      if (typeof body.price !== "number" || body.price < 0) problems.push("price: number >= 0");
      if (!CURRENCIES.includes(body.currency)) problems.push(`currency: one of ${CURRENCIES}`);
      if (typeof body.category !== "string") problems.push("category: required");
    }
    if (problems.length) return send(res, 422, { error: "invalid product", details: problems });
    const product = createProduct(body);
    return send(res, 201, render(product), { Location: `/products/${product.id}` });
  }

  // --- ContractSentinel hooks (test environments only) ---------------------------
  if (req.method === "POST" && path === "/_contract/state") {
    const body = (await readJson(req)) || {};
    if (body.action === "teardown") {
      reset();
      return send(res, 200, { ok: true });
    }
    const handler = STATES[body.state];
    if (!handler) return send(res, 400, { error: `unknown provider state '${body.state}'`, known: Object.keys(STATES) });
    handler(body.params || {});
    return send(res, 200, { ok: true, state: body.state });
  }

  if (req.method === "POST" && path === "/_contract/messages") {
    const body = (await readJson(req)) || {};
    if (body.id !== "product-price-changed") return send(res, 404, { error: `no producer for '${body.id}'` });
    const product = products.get(10) || SEED[0];
    return send(res, 200, {
      payload: { productId: product.id, oldPrice: product.price, newPrice: 19.99, currency: product.currency, changedAt: now() },
      metadata: { contentType: "application/json" },
    });
  }

  send(res, 404, { error: `no route for ${req.method} ${path}` });
});

const port = Number(process.env.PORT || 8101);
server.listen(port, "127.0.0.1", () => console.log(`node product-service listening on http://127.0.0.1:${port}`));
