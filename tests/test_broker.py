"""Tests for the broker: SQLite store, can-i-deploy, REST API with token auth, RemoteBroker and open_broker."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from starlette.testclient import TestClient

from contractsentinel._server import BackgroundServer, free_port
from contractsentinel.broker import (
    BrokerAuthError,
    BrokerConflictError,
    BrokerError,
    BrokerInputError,
    BrokerStore,
    ContractToVerify,
    DeployDecision,
    MatrixRow,
    RemoteBroker,
    create_broker_app,
    open_broker,
)
from contractsentinel.contract import Contract

SHOP_SPEC = yaml.safe_load((Path(__file__).parent / "fixtures" / "platform" / "shop.v1.yaml").read_text())
TOKEN = "s3cret-token"


def make_contract(consumer: str = "web", provider: str = "shop", *, field: str = "name", messages: bool = False) -> Contract:
    data: dict[str, Any] = {
        "consumer": consumer,
        "provider": provider,
        "interactions": [{
            "id": "get-product",
            "request": {"method": "GET", "path": "/products/10"},
            "response": {"status": 200, "body": {"id": {"$type": "integer", "$example": 10},
                                                 field: {"$type": "string", "$example": "x"}}},
        }],
    }
    if messages:
        data["messages"] = [{"id": "evt", "payload": {"a": 1}}]
    return Contract.from_dict(data)


@pytest.fixture()
def store() -> BrokerStore:
    with BrokerStore() as broker:
        yield broker


def verify(store: Any, contract: Contract, provider_version: str, success: bool = True) -> dict[str, Any]:
    return store.record_verification(provider=contract.provider, provider_version=provider_version,
                                     consumer=contract.consumer, content_hash=contract.content_hash(), success=success)


# ---------------------------------------------------------------------------
# Publishing (immutable versions)
# ---------------------------------------------------------------------------


def test_publish_is_idempotent_and_versions_are_immutable(store: BrokerStore) -> None:
    contract = make_contract()
    first = store.publish_contract(contract, "1.0.0", "main")
    assert first["created"] is True and first["content_hash"] == contract.content_hash() and first["branch"] == "main"
    again = store.publish_contract(contract, " 1.0.0 ", "feature")
    assert again["created"] is False and again["branch"] == "main" and again["created_at"] == first["created_at"]
    with pytest.raises(BrokerConflictError, match="already has a different contract.*immutable"):
        store.publish_contract(make_contract(field="title"), "1.0.0")
    assert store.get_contract("web", "shop", "1.0.0") == contract
    assert store.get_contract("web", "shop", "9.9.9") is None
    from_dict = store.publish_contract(make_contract(field="title").to_dict(), "1.0.1")
    assert from_dict["created"] is True


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"version": ""}, "'version' is required"),
        ({"version": None}, "'version' is required"),
        ({"version": 1.5}, "'version' must be a string"),
        ({"version": True}, "'version' must be a string"),
        ({"version": "1\n0"}, "control characters"),
        ({"version": "x" * 300}, "longer than 255"),
        ({"version": "1", "branch": ["main"]}, "'branch' must be a string"),
    ],
)
def test_publish_rejects_bad_fields(store: BrokerStore, kwargs: dict[str, Any], message: str) -> None:
    with pytest.raises(BrokerInputError, match=message):
        store.publish_contract(make_contract(), **kwargs)


def test_publish_rejects_bad_contracts(store: BrokerStore) -> None:
    with pytest.raises(BrokerInputError, match="not a valid contract"):
        store.publish_contract({"consumer": "a"}, "1")
    with pytest.raises(BrokerInputError, match="must be a contract"):
        store.publish_contract("nope", "1")  # type: ignore[arg-type]
    assert store.publish_contract(make_contract(), 7)["version"] == "7"  # integers are accepted as text


def test_specs_are_validated_and_immutable(store: BrokerStore) -> None:
    first = store.publish_spec("shop", "1.0.0", SHOP_SPEC, "main")
    assert first["created"] is True
    assert store.publish_spec("shop", "1.0.0", yaml.safe_dump(SHOP_SPEC))["created"] is False
    changed = {**SHOP_SPEC, "info": {"title": "changed", "version": "2"}}
    with pytest.raises(BrokerConflictError, match="different OpenAPI spec"):
        store.publish_spec("shop", "1.0.0", changed)
    assert store.get_spec("shop", "1.0.0")["info"]["title"] == "Shop API"
    assert store.get_spec("shop", "2.0.0") is None
    for bad, message in (
        ({"swagger": "2.0"}, "Swagger 2.0"),
        ("/etc/passwd", "must be an OpenAPI document"),
        ("openapi: [", "not valid YAML"),
        (["x"], "must be an OpenAPI document"),
    ):
        with pytest.raises(BrokerInputError, match=message):
            store.publish_spec("shop", "3.0.0", bad)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Verifications, deployments, contracts for verification
# ---------------------------------------------------------------------------


def test_record_verification_validates_and_reports_unknown_contracts(store: BrokerStore) -> None:
    contract = make_contract()
    store.publish_contract(contract, "1.0.0")
    result = store.record_verification(provider="shop", provider_version="2.0.0", consumer="web",
                                       content_hash=contract.content_hash(), success=True,
                                       results={"passed": 1}, branch="main")
    assert result["contract_known"] is True and result["success"] is True and result["id"] >= 1
    unknown = store.record_verification(provider="shop", provider_version="2.0.0", consumer="web",
                                        content_hash="0" * 64, success=False)
    assert unknown["contract_known"] is False
    with pytest.raises(BrokerInputError, match="'success' must be true or false"):
        store.record_verification(provider="shop", provider_version="2", consumer="web", content_hash="h", success="yes")  # type: ignore[arg-type]
    with pytest.raises(BrokerInputError, match="'results' must be an object"):
        store.record_verification(provider="shop", provider_version="2", consumer="web", content_hash="h", success=True,
                                  results=[1])  # type: ignore[arg-type]
    with pytest.raises(BrokerInputError, match="not JSON-serialisable"):
        store.record_verification(provider="shop", provider_version="2", consumer="web", content_hash="h", success=True,
                                  results={"x": object()})
    with pytest.raises(BrokerInputError, match="'content_hash' is required"):
        store.record_verification(provider="shop", provider_version="2", consumer="web", content_hash="", success=True)


def test_deployments_replace_the_previous_version(store: BrokerStore) -> None:
    assert store.deployed_version("shop", "prod") is None
    assert store.record_deployment("shop", "1.0.0", "prod")["replaced"] is None
    second = store.record_deployment("shop", "2.0.0", "prod")
    assert second["replaced"] == "1.0.0" and second["environment"] == "prod"
    store.record_deployment("shop", "1.5.0", "staging")
    assert store.deployed_version("shop", "prod") == "2.0.0"
    assert store.deployed_version("shop", "staging") == "1.5.0"
    with pytest.raises(BrokerInputError, match="'environment' is required"):
        store.record_deployment("shop", "1", " ")


def test_contracts_for_verification_branches_deployments_and_dedupe(store: BrokerStore) -> None:
    v1 = make_contract()
    v2 = make_contract(field="title")
    other = make_contract(consumer="mobile")
    store.publish_contract(v1, "1.0.0", "main")
    store.publish_contract(v1, "1.0.1", "main")  # same content: deduplicated
    store.publish_contract(v2, "2.0.0", "feature-x")
    store.publish_contract(other, "5.0.0", "main")
    store.publish_contract(make_contract(provider="billing"), "1.0.0", "main")
    store.record_deployment("web", "1.0.0", "prod")
    store.record_deployment("mobile", "5.0.0", "prod")
    main = store.contracts_for_verification("shop")
    assert [(c.consumer, c.version) for c in main] == [("mobile", "5.0.0"), ("web", "1.0.1")]
    web = next(c for c in main if c.consumer == "web")
    assert web.reasons == ["latest from branch main", "deployed in prod"]
    assert web.content_hash == v1.content_hash() and web.contract == v1
    both = store.contracts_for_verification("shop", ("main", "feature-x"))
    assert {c.version for c in both} == {"5.0.0", "1.0.1", "2.0.0"}
    feature = store.contracts_for_verification("shop", "feature-x")
    assert [(c.version, c.reasons) for c in feature] == [
        ("2.0.0", ["latest from branch feature-x"]), ("5.0.0", ["deployed in prod"]), ("1.0.0", ["deployed in prod"])]
    round_trip = ContractToVerify.from_dict(web.to_dict())
    assert round_trip == web


def test_a_contract_is_pending_until_the_provider_has_passed_it_once(store: BrokerStore) -> None:
    def pending(provider: str = "shop") -> dict[str, bool]:
        return {c.version: c.pending for c in store.contracts_for_verification(provider, ("main", "next"))}

    contract, changed = make_contract(), make_contract(field="title")
    store.publish_contract(contract, "1", "main")
    assert pending() == {"1": True}
    verify(store, contract, "10", success=False)
    assert pending() == {"1": True}  # a failure is not a first pass
    verify(store, contract, "11")
    verify(store, contract, "12", success=False)
    assert pending() == {"1": False}  # passed once: later failures count
    store.publish_contract(changed, "2", "next")
    assert pending() == {"1": False, "2": True}  # changed content starts again
    # another consumer or provider passing something never clears it
    store.record_verification(provider="other", provider_version="1", consumer="web",
                              content_hash=changed.content_hash(), success=True)
    store.record_verification(provider="shop", provider_version="1", consumer="mobile",
                              content_hash=changed.content_hash(), success=True)
    assert pending() == {"1": False, "2": True}
    # an answer from a 0.1 broker has no "pending": treated as not pending, so failures still fail
    old_answer = store.contracts_for_verification("shop", "next")[0].to_dict()
    assert ContractToVerify.from_dict(old_answer).pending is True
    del old_answer["pending"]
    assert ContractToVerify.from_dict(old_answer).pending is False


@pytest.mark.parametrize("first_branch", ["feature-x", None])
def test_a_version_republished_on_another_branch_is_verified_there(store: BrokerStore, first_branch: str | None) -> None:
    """A fast-forward merge publishes the same commit SHA again, now from main."""
    store.publish_contract(make_contract(), "sha1", "main")
    changed = make_contract(field="title")
    store.publish_contract(changed, "sha2", first_branch)
    store.publish_contract(make_contract(consumer="mobile"), "m1", "main")
    assert store.publish_contract(changed, "sha2", "main")["created"] is False
    assert [(c.consumer, c.version) for c in store.contracts_for_verification("shop")] == [("mobile", "m1"), ("web", "sha2")]
    # a CI re-run of the old commit does not make it the latest again; a new version does
    store.publish_contract(make_contract(), "sha1", "main")
    assert store.contracts_for_verification("shop")[1].version == "sha2"
    store.publish_contract(make_contract(), "sha3", "main")
    assert store.contracts_for_verification("shop")[1].version == "sha3"


def test_a_database_made_by_0_1_0_keeps_working(tmp_path: Path) -> None:
    """The fixture is a dump of a file written by the 0.1.0 code."""
    path = tmp_path / "broker.db"
    old = sqlite3.connect(path)
    old.executescript((Path(__file__).parent / "fixtures" / "broker-0.1.0.sql").read_text(encoding="utf-8"))
    old.close()
    with BrokerStore(path) as store:
        assert [(c.consumer, c.version) for c in store.contracts_for_verification("shop")] == [
            ("mobile", "5.0.0"), ("web", "1.0.0")]
        assert [c.pending for c in store.contracts_for_verification("shop")] == [True, False]
        assert store.can_i_deploy("web", "1.0.0", "prod").ok
        assert not store.can_i_deploy("shop", "11", "prod").ok
        store.publish_contract(make_contract(field="title"), "2.0.0", "main")
        assert store.contracts_for_verification("shop")[1].version == "2.0.0"
    with BrokerStore(path) as store:  # and opening it again changes nothing
        assert store.contracts_for_verification("shop")[1].version == "2.0.0"
        assert len(store.matrix()) == 4


# ---------------------------------------------------------------------------
# can-i-deploy: every branch
# ---------------------------------------------------------------------------


def test_can_i_deploy_unknown_version_is_no(store: BrokerStore) -> None:
    decision = store.can_i_deploy("web", "9.9.9", "prod")
    assert not decision.ok and decision.rows == [] and "unknown to the broker" in decision.reason


def test_can_i_deploy_consumer_branches(store: BrokerStore) -> None:
    contract = make_contract()
    store.publish_contract(contract, "1.0.0")
    decision = store.can_i_deploy("web", "1.0.0", "prod")
    assert decision.ok and "not deployed in prod" in decision.rows[0].reason  # no provider deployed
    store.record_deployment("shop", "2.0.0", "prod")
    never = store.can_i_deploy("web", "1.0.0", "prod")
    assert not never.ok and "never verified" in never.rows[0].reason and "no OpenAPI spec" in never.rows[0].reason
    verify(store, contract, "2.0.0", success=True)
    verified = store.can_i_deploy("web", "1.0.0", "prod")
    assert verified.ok and verified.rows[0].reason.startswith("verified by shop 2.0.0")
    assert verified.rows[0].provider_version == "2.0.0"
    verify(store, contract, "2.0.0", success=False)  # the latest result wins
    failed = store.can_i_deploy("web", "1.0.0", "prod")
    assert not failed.ok and "failed" in failed.rows[0].reason
    store.publish_spec("shop", "2.0.0", SHOP_SPEC)
    assert not store.can_i_deploy("web", "1.0.0", "prod").ok  # a spec never overrides a failed verification


def test_can_i_deploy_reuses_verification_of_unchanged_contract(store: BrokerStore) -> None:
    contract = make_contract()
    store.publish_contract(contract, "1.0.0")
    store.record_deployment("shop", "2.0.0", "prod")
    verify(store, contract, "2.0.0")
    store.publish_contract(contract, "1.0.1")  # same content, new version: no new verification needed
    assert store.can_i_deploy("web", "1.0.1", "prod").ok


def test_can_i_deploy_bi_directional_fallback(store: BrokerStore) -> None:
    store.record_deployment("shop", "2.0.0", "prod")
    store.publish_spec("shop", "2.0.0", SHOP_SPEC)
    good = make_contract()
    store.publish_contract(good, "1.0.0")
    decision = store.can_i_deploy("web", "1.0.0", "prod")
    assert decision.ok and decision.rows[0].reason.startswith("compatible with provider OpenAPI (bi-directional)")
    bad = make_contract(field="colour")
    store.publish_contract(bad, "1.1.0")
    incompatible = store.can_i_deploy("web", "1.1.0", "prod")
    assert not incompatible.ok and "not compatible" in incompatible.rows[0].reason and "$.body.colour" in incompatible.rows[0].reason
    with_messages = make_contract(field="title", messages=True)
    store.publish_contract(with_messages, "1.2.0")
    msg = store.can_i_deploy("web", "1.2.0", "prod")
    assert not msg.ok and "message interaction(s) evt" in msg.rows[0].reason


def test_can_i_deploy_fails_closed_when_the_fallback_errors(store: BrokerStore, monkeypatch: pytest.MonkeyPatch) -> None:
    store.record_deployment("shop", "2.0.0", "prod")
    store.publish_spec("shop", "2.0.0", SHOP_SPEC)
    store.publish_contract(make_contract(), "1.0.0")

    def explode(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("checker crashed")

    monkeypatch.setattr("contractsentinel.openapi.check_compatibility", explode)
    decision = store.can_i_deploy("web", "1.0.0", "prod")
    assert not decision.ok and "failed: checker crashed" in decision.rows[0].reason


def test_can_i_deploy_provider_side(store: BrokerStore) -> None:
    web, mobile = make_contract(), make_contract(consumer="mobile", field="title")
    store.publish_contract(web, "1.0.0")
    store.publish_contract(mobile, "3.0.0")
    store.record_deployment("web", "1.0.0", "prod")
    store.record_deployment("mobile", "3.0.0", "prod")
    store.record_deployment("admin", "1.0.0", "prod")  # deployed consumer with no contract: ignored
    verify(store, web, "4.0.0", success=True)
    decision = store.can_i_deploy("shop", "4.0.0", "prod")
    assert not decision.ok
    rows = {r.consumer: r for r in decision.rows}
    assert rows["web"].ok and not rows["mobile"].ok and "never verified" in rows["mobile"].reason
    assert decision.reason == "1 of 2 relationship(s) are not safe"
    verify(store, mobile, "4.0.0", success=False)
    assert "failed" in {r.consumer: r for r in store.can_i_deploy("shop", "4.0.0", "prod").rows}["mobile"].reason
    verify(store, mobile, "4.0.0", success=True)
    assert store.can_i_deploy("shop", "4.0.0", "prod").ok
    store.publish_spec("shop", "5.0.0", SHOP_SPEC)  # no verifications: spec fallback for each deployed consumer
    spec_only = {r.consumer: r for r in store.can_i_deploy("shop", "5.0.0", "prod").rows}
    assert spec_only["web"].ok and "bi-directional" in spec_only["web"].reason
    assert not spec_only["mobile"].ok and "$.body.title" in spec_only["mobile"].reason  # reads an undocumented field
    empty_env = store.can_i_deploy("shop", "5.0.0", "qa")
    assert empty_env.ok and empty_env.rows == [] and "no contract involves" in empty_env.reason


def test_decision_formats_round_trip(store: BrokerStore) -> None:
    contract = make_contract()
    store.publish_contract(contract, "1.0.0")
    store.record_deployment("shop", "2.0.0", "prod")
    decision = store.can_i_deploy("web", "1.0.0", "prod")
    assert DeployDecision.from_dict(decision.to_dict()) == decision
    assert MatrixRow.from_dict(decision.rows[0].to_dict()) == decision.rows[0]
    text = decision.to_text()
    assert text.startswith("can-i-deploy web 1.0.0 to prod: NO") and "FAIL web 1.0.0 -> shop 2.0.0" in text
    markdown = decision.to_markdown()
    assert "### can-i-deploy web 1.0.0 to prod: NO" in markdown and "❌" in markdown
    verify(store, contract, "2.0.0")
    assert "✅" in store.can_i_deploy("web", "1.0.0", "prod").to_markdown()


def test_matrix_and_pacticipants(store: BrokerStore) -> None:
    contract = make_contract()
    store.publish_contract(contract, "1.0.0", "main")
    store.publish_contract(make_contract(consumer="mobile"), "2.0.0")
    verify(store, contract, "7.0.0")
    store.record_deployment("shop", "7.0.0", "prod")
    store.publish_spec("search", "1.0.0", SHOP_SPEC)
    rows = store.matrix()
    assert [(r["consumer"], r["provider_version"], r["success"]) for r in rows] == [("web", "7.0.0", True), ("mobile", None, None)]
    assert len(store.matrix(consumer="web")) == 1 and len(store.matrix(provider="nobody")) == 0
    people = {p["name"]: p for p in store.pacticipants()}
    assert people["shop"]["roles"] == ["provider"] and people["shop"]["deployed"] == {"prod": "7.0.0"}
    assert people["web"]["roles"] == ["consumer"] and people["web"]["latest_version"] == "1.0.0"
    assert people["search"]["roles"] == ["provider"]


# ---------------------------------------------------------------------------
# SQLite file: WAL, persistence, concurrency, bad paths
# ---------------------------------------------------------------------------


def test_file_database_uses_wal_and_persists(tmp_path: Path) -> None:
    path = tmp_path / "broker.db"
    with BrokerStore(path) as broker:
        broker.publish_contract(make_contract(), "1.0.0")
        assert broker._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert broker._conn.execute("PRAGMA busy_timeout").fetchone()[0] == 10_000
        assert repr(broker) == f"BrokerStore({str(path)!r})"
    with BrokerStore(path) as again:
        assert again.get_contract("web", "shop", "1.0.0") == make_contract()


def test_concurrent_writers_on_one_file(tmp_path: Path) -> None:
    path = tmp_path / "shared.db"
    stores = [BrokerStore(path), BrokerStore(path)]  # two connections, as two server processes would have
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        broker = stores[index % 2]
        try:
            for n in range(15):
                contract = make_contract(consumer=f"c{index}", field=f"f{n}")
                broker.publish_contract(contract, f"{n}.0.0")
                verify(broker, contract, f"p{index}")
                broker.record_deployment(f"c{index}", f"{n}.0.0", "prod")
                broker.can_i_deploy(f"c{index}", f"{n}.0.0", "prod")
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert errors == []
    with BrokerStore(path) as check:
        assert len(check.matrix()) == 8 * 15
        assert {check.deployed_version(f"c{i}", "prod") for i in range(8)} == {"14.0.0"}
    for broker in stores:
        broker.close()


def test_failed_transaction_rolls_back(store: BrokerStore, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(BrokerStore, "_register_version", staticmethod(boom))
    with pytest.raises(sqlite3.OperationalError):
        store.publish_contract(make_contract(), "1.0.0")
    monkeypatch.undo()
    assert store.get_contract("web", "shop", "1.0.0") is None
    assert store.publish_contract(make_contract(), "1.0.0")["created"] is True


def test_unusable_database_path_is_a_broker_error(tmp_path: Path) -> None:
    with pytest.raises(BrokerError, match="cannot open broker database"):
        BrokerStore(tmp_path / "missing-dir" / "x.db")
    not_a_db = tmp_path / "junk.db"
    not_a_db.write_bytes(b"this is not sqlite" * 100)
    with pytest.raises(BrokerError, match="broker database"):
        BrokerStore(not_a_db)


# ---------------------------------------------------------------------------
# REST API
# ---------------------------------------------------------------------------


@pytest.fixture()
def api(store: BrokerStore) -> TestClient:
    return TestClient(create_broker_app(store, token=TOKEN), headers={"Authorization": f"Bearer {TOKEN}"})


def test_health_is_public_and_everything_else_needs_the_token(store: BrokerStore) -> None:
    client = TestClient(create_broker_app(store, token=TOKEN))
    assert client.get("/health").json()["status"] == "ok"
    for path in ("/", "/pacticipants", "/matrix", "/can-i-deploy?pacticipant=a&version=1&environment=p"):
        response = client.get(path)
        assert response.status_code == 401 and response.headers["www-authenticate"].startswith("Bearer")
        assert "bearer token" in response.json()["error"]
    wrong = client.get("/pacticipants", headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401
    assert client.post("/contracts", json={}).status_code == 401
    open_client = TestClient(create_broker_app(store))
    assert open_client.get("/pacticipants").json() == {"pacticipants": []}


def test_rest_full_flow(api: TestClient) -> None:
    contract = make_contract()
    created = api.post("/contracts", json={"contract": contract.to_dict(), "version": "1.0.0", "branch": "main"})
    assert created.status_code == 201 and created.json()["created"] is True
    again = api.post("/contracts", json={"contract": contract.to_yaml(), "version": "1.0.0"})
    assert again.status_code == 200 and again.json()["created"] is False
    conflict = api.post("/contracts", json={"contract": make_contract(field="t").to_dict(), "version": "1.0.0"})
    assert conflict.status_code == 409 and "immutable" in conflict.json()["error"]
    assert api.get("/contracts/web/shop/1.0.0").json() == contract.to_dict()
    missing = api.get("/contracts/web/shop/2.0.0")
    assert missing.status_code == 404 and "no contract from web 2.0.0" in missing.json()["error"]
    to_verify = api.get("/providers/shop/contracts-for-verification?branch=main,dev").json()
    assert to_verify["provider"] == "shop" and to_verify["contracts"][0]["reasons"] == ["latest from branch main"]
    assert api.get("/providers/shop/contracts-for-verification").json()["contracts"]
    verification = api.post("/verifications", json={"provider": "shop", "provider_version": "2.0.0", "consumer": "web",
                                                     "content_hash": contract.content_hash(), "success": True,
                                                     "results": {"passed": 1}})
    assert verification.status_code == 201 and verification.json()["contract_known"] is True
    deployment = api.post("/deployments", json={"pacticipant": "shop", "version": "2.0.0", "environment": "prod"})
    assert deployment.status_code == 201
    assert api.get("/deployed-version?pacticipant=shop&environment=prod").json()["version"] == "2.0.0"
    decision = api.get("/can-i-deploy", params={"pacticipant": "web", "version": "1.0.0", "environment": "prod"}).json()
    assert decision["ok"] is True and decision["rows"][0]["provider_version"] == "2.0.0"
    spec = api.post("/specs", json={"provider": "shop", "version": "2.0.0", "spec": yaml.safe_dump(SHOP_SPEC)})
    assert spec.status_code == 201
    assert api.post("/specs", json={"provider": "shop", "version": "2.0.0", "spec": SHOP_SPEC}).status_code == 200
    assert api.get("/specs/shop/2.0.0").json()["info"]["title"] == "Shop API"
    assert api.get("/specs/shop/9.0.0").status_code == 404
    assert len(api.get("/matrix?consumer=web").json()["matrix"]) == 1
    assert {p["name"] for p in api.get("/pacticipants").json()["pacticipants"]} == {"web", "shop"}
    page = api.get("/")
    assert page.status_code == 200 and "ContractSentinel broker" in page.text and "web" in page.text


@pytest.mark.parametrize(
    ("method", "path", "payload", "message"),
    [
        ("post", "/contracts", None, "request body must be a JSON object"),
        ("post", "/contracts", "not json", "not valid JSON"),
        ("post", "/contracts", [1], "must be a JSON object"),
        ("post", "/contracts", {"version": "1"}, "field 'contract' is required"),
        ("post", "/contracts", {"contract": 5, "version": "1"}, "field 'contract' must be an object"),
        ("post", "/contracts", {"contract": {"consumer": "a"}, "version": "1"}, "field 'contract' is not a valid contract"),
        ("post", "/contracts", {"contract": "consumer: [", "version": "1"}, "not a valid contract"),
        ("post", "/contracts", {"contract": {"consumer": "a", "provider": "b"}}, "field 'version' is required"),
        ("post", "/contracts", {"contract": {"consumer": "a", "provider": "b"}, "version": 1.5}, "'version' must be a string"),
        ("post", "/verifications", {"provider": "a"}, "field 'success' is required"),
        ("post", "/verifications", {"success": True, "results": [1]}, "field 'results' must be an object"),
        ("post", "/verifications", {"success": True, "provider": "a"}, "field 'provider_version' is required"),
        ("post", "/deployments", {"pacticipant": "a", "version": "1"}, "field 'environment' is required"),
        ("post", "/specs", {"provider": "a", "version": "1"}, "field 'spec' is required"),
        ("post", "/specs", {"provider": "a", "version": "1", "spec": "openapi: ["}, "not valid YAML"),
        ("post", "/specs", {"provider": "a", "version": "1", "spec": "/etc/passwd"}, "must be an OpenAPI document"),
        ("post", "/specs", {"provider": "a", "version": "1", "spec": {"swagger": "2.0"}}, "Swagger 2.0"),
        ("get", "/can-i-deploy?pacticipant=a&version=1", None, "query parameter 'environment' is required"),
        ("get", "/deployed-version?pacticipant=a", None, "query parameter 'environment' is required"),
    ],
)
def test_rest_input_errors_are_400_and_name_the_field(api: TestClient, method: str, path: str, payload: Any, message: str) -> None:
    if method == "post":
        if isinstance(payload, str):
            response = api.post(path, content=payload, headers={"Content-Type": "application/json"})
        elif payload is None:
            response = api.post(path)
        else:
            response = api.post(path, json=payload)
    else:
        response = api.get(path)
    assert response.status_code == 400, response.text
    assert message in response.json()["error"]


def test_rest_unknown_routes_and_methods_are_json(api: TestClient) -> None:
    missing = api.get("/does-not-exist")
    assert missing.status_code == 404 and missing.json() == {"error": "no such endpoint: GET /does-not-exist"}
    wrong = api.delete("/contracts")
    assert wrong.status_code == 405 and "not allowed" in wrong.json()["error"]


def test_rest_internal_errors_have_no_traceback(store: BrokerStore, monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(create_broker_app(store), raise_server_exceptions=False)

    def crash(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("secret internals")

    monkeypatch.setattr(store, "pacticipants", crash)
    response = client.get("/pacticipants")
    assert response.status_code == 500 and response.json() == {"error": "internal broker error (RuntimeError)"}

    def broker_failure(*args: Any, **kwargs: Any) -> None:
        raise BrokerError("database is locked")

    monkeypatch.setattr(store, "matrix", broker_failure)
    failure = client.get("/matrix")
    assert failure.status_code == 500 and failure.json() == {"error": "database is locked"}


def test_overview_escapes_html(api: TestClient, store: BrokerStore) -> None:
    store.publish_contract(make_contract(consumer="<script>alert(1)</script>"), "1.0.0")
    page = api.get("/").text
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page
    with BrokerStore() as fresh:
        empty = TestClient(create_broker_app(fresh)).get("/").text
    assert "nothing published yet" in empty and "no contracts yet" in empty


# ---------------------------------------------------------------------------
# RemoteBroker and open_broker
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def served() -> Any:
    backing = BrokerStore()
    with BackgroundServer(create_broker_app(backing, token=TOKEN)) as server:
        yield server.url, backing
    backing.close()


def test_remote_broker_round_trips(served: tuple[str, BrokerStore]) -> None:
    url, _ = served
    with RemoteBroker(url, TOKEN) as remote:
        assert remote.health()["status"] == "ok" and repr(remote) == f"RemoteBroker({url!r})"
        contract = make_contract(consumer="remote-web")
        assert remote.publish_contract(contract, "1.0.0", "main")["created"] is True
        assert remote.publish_contract(contract.to_dict(), "1.0.0")["created"] is False
        assert remote.get_contract("remote-web", "shop", "1.0.0") == contract
        assert remote.get_contract("remote-web", "shop", "0.0.1") is None
        items = remote.contracts_for_verification("shop", "main")
        assert any(isinstance(i, ContractToVerify) and i.consumer == "remote-web" for i in items)
        assert remote.record_verification(provider="shop", provider_version="r2", consumer="remote-web",
                                          content_hash=contract.content_hash(), success=True)["contract_known"]
        assert remote.record_deployment("shop", "r2", "remote-env")["version"] == "r2"
        assert remote.deployed_version("shop", "remote-env") == "r2"
        assert remote.deployed_version("shop", "nowhere") is None
        decision = remote.can_i_deploy("remote-web", "1.0.0", "remote-env")
        assert isinstance(decision, DeployDecision) and decision.ok
        assert isinstance(decision.rows[0], MatrixRow)
        assert remote.publish_spec("remote-shop", "1", SHOP_SPEC)["created"] is True
        assert remote.get_spec("remote-shop", "1")["openapi"] == "3.0.3"
        assert remote.get_spec("remote-shop", "2") is None
        assert remote.matrix(consumer="remote-web")[0]["provider_version"] == "r2"
        assert any(p["name"] == "remote-web" for p in remote.pacticipants())


def test_remote_broker_names_with_slashes(served: tuple[str, BrokerStore]) -> None:
    contract = make_contract("@org/web", "@org/shop")
    with RemoteBroker(served[0], TOKEN) as remote:
        remote.publish_contract(contract, "release/1", "main")
        remote.publish_spec("@org/shop", "release/2", SHOP_SPEC)
        assert [c.consumer for c in remote.contracts_for_verification("@org/shop")] == ["@org/web"]
        assert remote.get_contract("@org/web", "@org/shop", "release/1") == contract
        assert remote.get_spec("@org/shop", "release/2") is not None
    plain = httpx.get(f"{served[0]}/contracts/%40org%2Fweb/%40org%2Fshop/release/1", headers={"Authorization": f"Bearer {TOKEN}"})
    assert plain.status_code == 200 and plain.json()["consumer"] == "@org/web"
    short = httpx.get(f"{served[0]}/contracts/web/shop", headers={"Authorization": f"Bearer {TOKEN}"})
    assert short.status_code == 404 and "no such endpoint" in short.json()["error"]


def test_remote_broker_error_mapping(served: tuple[str, BrokerStore]) -> None:
    url, _ = served
    with RemoteBroker(url, "wrong") as wrong, pytest.raises(BrokerAuthError, match="rejected the request \\(401\\)"):
        wrong.pacticipants()
    with RemoteBroker(url, TOKEN) as remote:
        remote.publish_contract(make_contract(consumer="conflicted"), "1.0.0")
        with pytest.raises(BrokerConflictError, match="immutable"):
            remote.publish_contract(make_contract(consumer="conflicted", field="other"), "1.0.0")
        with pytest.raises(BrokerInputError, match="'version' is required"):
            remote.publish_contract(make_contract(), "")
    with RemoteBroker(f"http://127.0.0.1:{free_port()}", timeout=2) as down, pytest.raises(BrokerError, match="not reachable"):
        down.pacticipants()


def test_remote_broker_odd_responses() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/matrix":
            return httpx.Response(200, text="<html>not json</html>")
        if request.url.path == "/pacticipants":
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(503, json={"error": "maintenance"})

    with RemoteBroker("http://broker.test", transport=httpx.MockTransport(handler)) as remote:
        with pytest.raises(BrokerError, match="non-JSON response"):
            remote.matrix()
        with pytest.raises(BrokerError, match="broker error 502 .*bad gateway"):
            remote.pacticipants()
        with pytest.raises(BrokerError, match="503 .*maintenance"):
            remote.can_i_deploy("a", "1", "prod")


def test_open_broker_targets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, served: tuple[str, BrokerStore]) -> None:
    url, _ = served
    remote = open_broker(url, TOKEN)
    assert isinstance(remote, RemoteBroker) and remote.health()["status"] == "ok"
    remote.close()
    monkeypatch.setenv("CONTRACTSENTINEL_BROKER_TOKEN", TOKEN)
    with open_broker(url) as from_env_token:
        assert from_env_token.pacticipants() is not None  # token from the environment
    nested = tmp_path / "a" / "b" / "broker.db"
    local = open_broker(str(nested))
    assert isinstance(local, BrokerStore) and nested.parent.is_dir()
    local.close()
    with open_broker(":memory:") as memory:
        assert isinstance(memory, BrokerStore) and memory.path == ":memory:"
    monkeypatch.setenv("CONTRACTSENTINEL_BROKER", str(tmp_path / "env.db"))
    from_env = open_broker()
    assert from_env.path == str(tmp_path / "env.db")
    from_env.close()
    monkeypatch.delenv("CONTRACTSENTINEL_BROKER")
    monkeypatch.chdir(tmp_path)
    default = open_broker()
    assert Path(default.path) == Path(".contractsentinel/broker.db") and (tmp_path / ".contractsentinel").is_dir()
    default.close()
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(BrokerError, match="cannot create the directory"):
        open_broker(str(blocker / "sub" / "x.db"))
