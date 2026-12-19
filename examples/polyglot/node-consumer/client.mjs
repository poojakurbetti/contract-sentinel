// The web-shop's product client, written in JavaScript (Node 18+ / browsers: uses fetch).
// It is the code under test: the consumer tests run it against the ContractSentinel mock.

export class ProductNotFound extends Error {}

export class ProductClient {
  constructor(baseUrl) {
    this.baseUrl = baseUrl.replace(/\/$/, "");
  }

  async #request(method, path, body) {
    const res = await fetch(this.baseUrl + path, {
      method,
      headers: body === undefined
        ? { Accept: "application/json" }
        : { Accept: "application/json", "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const data = await res.json();
    if (res.status === 404) throw new ProductNotFound(data.error);
    if (!res.ok) throw new Error(`product-service answered ${res.status}: ${JSON.stringify(data)}`);
    return data;
  }

  async listProducts(category) {
    const query = category ? `?category=${encodeURIComponent(category)}` : "";
    const data = await this.#request("GET", `/products${query}`);
    return data.items.map((p) => ({ id: p.id, name: p.name, price: p.price, currency: p.currency }));
  }

  async getProduct(id) {
    const p = await this.#request("GET", `/products/${id}`);
    // discount may be missing or null: the contract says so, and the client handles both
    const finalPrice = p.discount ? p.price - p.discount : p.price;
    return { ...p, finalPrice, description: p.description ?? "" };
  }

  createProduct({ name, price, currency, category }) {
    return this.#request("POST", "/products", { name, price, currency, category });
  }
}
