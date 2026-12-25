BEGIN TRANSACTION;
CREATE TABLE contracts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    consumer TEXT NOT NULL,
    provider TEXT NOT NULL,
    version TEXT NOT NULL,
    branch TEXT,
    content_hash TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (consumer, provider, version)
);
INSERT INTO "contracts" VALUES(1,'web','shop','1.0.0','main','4195c967791e94a0d44d3ed6173302cee754309d3b3a8d59d1ebbeab4fba9d60','{"contractsentinel": 1, "consumer": "web", "provider": "shop", "interactions": [{"id": "get-product", "description": "get-product", "request": {"method": "GET", "path": "/products/10"}, "response": {"status": 200, "body": {"id": {"$type": "integer", "$example": 10}, "name": {"$type": "string", "$example": "x"}}}}]}','2026-12-25T14:20:33+00:00');
INSERT INTO "contracts" VALUES(2,'web','shop','2.0.0','feature-x','3b209ce095267b610dd1b4a467bac0b5ebeeda3cee9b6283e3a119e78033970e','{"contractsentinel": 1, "consumer": "web", "provider": "shop", "interactions": [{"id": "get-product", "description": "get-product", "request": {"method": "GET", "path": "/products/10"}, "response": {"status": 200, "body": {"id": {"$type": "integer", "$example": 10}, "title": {"$type": "string", "$example": "x"}}}}]}','2026-12-25T14:20:33+00:00');
INSERT INTO "contracts" VALUES(3,'mobile','shop','5.0.0','main','8ebfb2f78e92667942b470cb00e00e543bc7ed1587cdd784cadeb1495d1efa08','{"contractsentinel": 1, "consumer": "mobile", "provider": "shop", "interactions": [{"id": "get-product", "description": "get-product", "request": {"method": "GET", "path": "/products/10"}, "response": {"status": 200, "body": {"id": {"$type": "integer", "$example": 10}, "name": {"$type": "string", "$example": "x"}}}}]}','2026-12-25T14:20:33+00:00');
CREATE TABLE deployments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pacticipant TEXT NOT NULL,
    version TEXT NOT NULL,
    environment TEXT NOT NULL,
    deployed_at TEXT NOT NULL,
    undeployed_at TEXT
);
INSERT INTO "deployments" VALUES(1,'shop','10','prod','2026-12-25T14:20:33+00:00',NULL);
INSERT INTO "deployments" VALUES(2,'web','1.0.0','prod','2026-12-25T14:20:33+00:00',NULL);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO "meta" VALUES('schema_version','1');
CREATE TABLE specs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    version TEXT NOT NULL,
    branch TEXT,
    content_hash TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (provider, version)
);
INSERT INTO "specs" VALUES(1,'shop','10','main','a614118264b78fe0bcf3b3e7a4520c88e44062a88f1ce2249077302d092e2449','{"components":{"schemas":{"Cat":{"allOf":[{"$ref":"#/components/schemas/PetBase"},{"properties":{"livesLeft":{"type":"integer"}},"required":["livesLeft"],"type":"object"}]},"Dog":{"allOf":[{"$ref":"#/components/schemas/PetBase"},{"properties":{"barks":{"type":"boolean"}},"required":["barks"],"type":"object"}]},"Error":{"properties":{"error":{"type":"string"}},"required":["error"],"type":"object"},"Lion":{"properties":{"kind":{"type":"string"},"mane":{"type":"boolean"}},"required":["kind","mane"],"type":"object"},"Money":{"minimum":0,"type":"number"},"NewProduct":{"additionalProperties":false,"properties":{"currency":{"enum":["EUR","USD"],"type":"string"},"name":{"minLength":1,"type":"string"},"price":{"exclusiveMinimum":true,"minimum":0,"type":"number"},"tags":{"items":{"type":"string"},"type":"array"}},"required":["name","price","currency"],"type":"object"},"Node":{"properties":{"children":{"items":{"$ref":"#/components/schemas/Node"},"type":"array"},"name":{"type":"string"}},"required":["name"],"type":"object"},"Pet":{"discriminator":{"mapping":{"cat":"Cat","doggo":"#/components/schemas/Dog"},"propertyName":"petType"},"oneOf":[{"$ref":"#/components/schemas/Cat"},{"$ref":"#/components/schemas/Dog"}]},"PetBase":{"properties":{"name":{"type":"string"},"petType":{"type":"string"}},"required":["petType","name"],"type":"object"},"Product":{"properties":{"createdAt":{"format":"date-time","type":"string"},"currency":{"enum":["EUR","USD"],"type":"string"},"discount":{"nullable":true,"type":"number"},"id":{"readOnly":true,"type":"integer"},"name":{"minLength":1,"type":"string"},"price":{"$ref":"#/components/schemas/Money"},"sku":{"example":"ABC-123","pattern":"^[A-Z]{3}-\\d{3}$","type":"string"},"tags":{"items":{"type":"string"},"type":"array"}},"required":["id","name","price","currency"],"type":"object"},"Tiger":{"properties":{"kind":{"type":"string"},"stripes":{"type":"integer"}},"required":["kind","stripes"],"type":"object"}}},"info":{"title":"Shop API","version":"1.0.0"},"openapi":"3.0.3","paths":{"/animals/{id}":{"get":{"operationId":"getAnimal","parameters":[{"in":"path","name":"id","required":true,"schema":{"type":"string"}}],"responses":{"200":{"content":{"application/json":{"schema":{"discriminator":{"propertyName":"kind"},"oneOf":[{"$ref":"#/components/schemas/Lion"},{"$ref":"#/components/schemas/Tiger"}]}}},"description":"an animal (implicit discriminator values)"}}}},"/pets/{id}":{"get":{"operationId":"getPet","parameters":[{"in":"path","name":"id","required":true,"schema":{"type":"string"}}],"responses":{"200":{"content":{"application/json":{"schema":{"$ref":"#/components/schemas/Pet"}}},"description":"a pet"}}}},"/products":{"get":{"operationId":"listProducts","parameters":[{"in":"query","name":"category","schema":{"enum":["lamps","desks"],"type":"string"}},{"in":"query","name":"limit","schema":{"maximum":100,"minimum":1,"type":"integer"}}],"responses":{"200":{"content":{"application/json":{"schema":{"items":{"$ref":"#/components/schemas/Product"},"type":"array"}}},"description":"products"}},"summary":"List products"},"post":{"operationId":"createProduct","requestBody":{"content":{"application/json":{"schema":{"$ref":"#/components/schemas/NewProduct"}}},"required":true},"responses":{"201":{"content":{"application/json":{"schema":{"$ref":"#/components/schemas/Product"}}},"description":"created"},"400":{"content":{"application/json":{"schema":{"$ref":"#/components/schemas/Error"}}},"description":"invalid"}},"summary":"Create a product"}},"/products/search":{"get":{"operationId":"searchProducts","parameters":[{"in":"query","name":"q","required":true,"schema":{"type":"string"}}],"responses":{"200":{"content":{"application/json":{"schema":{"items":{"$ref":"#/components/schemas/Product"},"type":"array"}}},"description":"matches"}}}},"/products/{id}":{"get":{"operationId":"getProduct","responses":{"200":{"content":{"application/json":{"schema":{"$ref":"#/components/schemas/Product"}}},"description":"the product"},"404":{"content":{"application/json":{"schema":{"$ref":"#/components/schemas/Error"}}},"description":"not found"}},"summary":"Fetch one product"},"parameters":[{"in":"path","name":"id","required":true,"schema":{"example":10,"type":"integer"}}]},"/tree":{"get":{"operationId":"getTree","responses":{"200":{"content":{"application/json":{"schema":{"$ref":"#/components/schemas/Node"}}},"description":"a recursive tree"}}}}},"servers":[{"url":"https://api.example.com/v1"}]}','2026-12-25T14:20:33+00:00');
CREATE TABLE verifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    provider_version TEXT NOT NULL,
    consumer TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    success INTEGER NOT NULL,
    results TEXT,
    branch TEXT,
    created_at TEXT NOT NULL
);
INSERT INTO "verifications" VALUES(1,'shop','10','web','4195c967791e94a0d44d3ed6173302cee754309d3b3a8d59d1ebbeab4fba9d60',1,NULL,NULL,'2026-12-25T14:20:33+00:00');
INSERT INTO "verifications" VALUES(2,'shop','11','web','4195c967791e94a0d44d3ed6173302cee754309d3b3a8d59d1ebbeab4fba9d60',0,'{"passed": false, "results": [{"interaction_id": "get-product", "passed": false, "error": null, "mismatches": [{"path": "$.body.name", "message": "required field is missing"}]}]}','main','2026-12-25T14:20:33+00:00');
CREATE TABLE versions (
    pacticipant TEXT NOT NULL,
    version TEXT NOT NULL,
    branch TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (pacticipant, version)
);
INSERT INTO "versions" VALUES('web','1.0.0','main','2026-12-25T14:20:33+00:00');
INSERT INTO "versions" VALUES('web','2.0.0','feature-x','2026-12-25T14:20:33+00:00');
INSERT INTO "versions" VALUES('mobile','5.0.0','main','2026-12-25T14:20:33+00:00');
INSERT INTO "versions" VALUES('shop','10','main','2026-12-25T14:20:33+00:00');
INSERT INTO "versions" VALUES('shop','11','main','2026-12-25T14:20:33+00:00');
CREATE INDEX ix_contracts_provider ON contracts (provider, branch);
CREATE INDEX ix_verifications_key ON verifications (provider, provider_version, consumer, content_hash);
CREATE INDEX ix_deployments_env ON deployments (environment, undeployed_at);
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('contracts',3);
INSERT INTO "sqlite_sequence" VALUES('verifications',2);
INSERT INTO "sqlite_sequence" VALUES('deployments',2);
INSERT INTO "sqlite_sequence" VALUES('specs',1);
COMMIT;
