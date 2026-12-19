"""The demo is the working model: every one of its ten expected outcomes must happen."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from contractsentinel.contract import Contract, lint_file

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_DIR = REPO_ROOT / "examples" / "demo"


def test_demo_contract_lints_clean() -> None:
    path = DEMO_DIR / "contracts" / "web-shop--product-service.yaml"
    assert lint_file(path) == []
    contract = Contract.load(path)
    used = str(contract.to_dict())
    for matcher in ("$optional", "$nullable", "$enum", "$format", "$eachLike", "$regex"):
        assert matcher in used, f"the demo contract should show {matcher}"
    assert contract.messages and contract.provider_states


def test_run_demo_all_ten_outcomes(capsys: pytest.CaptureFixture[str]) -> None:
    from examples.demo import run_demo

    code = run_demo.main()
    out = capsys.readouterr().out
    assert code == 0, out
    for step in range(1, 11):
        assert f"[{step}/10]" in out
    assert "✘ " not in out.split("=" * 72)[-1]  # the summary line
    assert "$.body.price" in out
    assert "can-i-deploy product-service 2.0.0 --to production → NO" in out
    assert "All 10 expected outcomes happened" in out


def test_demo_reports_failure_when_an_outcome_is_missing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from examples.demo import run_demo

    def broken_lint(self: run_demo.Demo) -> run_demo.Outcome:
        raise RuntimeError("simulated crash")

    monkeypatch.setattr(run_demo, "STEPS", [("Lint the consumer contract", "step_lint")])
    monkeypatch.setattr(run_demo.Demo, "step_lint", broken_lint)
    assert run_demo.main() == 1
    out = capsys.readouterr().out
    assert "unexpected error: RuntimeError: simulated crash" in out and "did NOT happen" in out


def test_consumer_contract_tests_pass() -> None:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO_ROOT / "src"), str(REPO_ROOT)])}
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", str(DEMO_DIR / "web_shop")],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "6 passed" in proc.stdout


def test_product_service_contract_hooks() -> None:
    from examples.demo.product_service import create_app
    from starlette.testclient import TestClient

    with pytest.raises(ValueError):
        create_app("v3")
    client = TestClient(create_app("v1"))
    assert client.post("/_contract/state", json={"action": "setup", "state": "nope"}).status_code == 400
    assert client.post("/_contract/state", json={"state": "product exists", "params": {"id": 77}}).status_code == 200
    assert client.get("/products/77").status_code == 200
    assert (
        client.post("/_contract/state", json={"state": "products exist", "params": {"category": "garden"}}).status_code
        == 200
    )
    assert client.get("/products", params={"category": "garden"}).json()["total"] == 1
    assert client.post("/_contract/state", json={"action": "teardown", "state": "product exists"}).status_code == 200
    assert client.get("/products/77").status_code == 404
    assert client.post("/_contract/messages", json={"id": "other"}).status_code == 404
    assert client.post("/products", content=b"not json").status_code == 422
    assert client.post("/products", json=[1]).status_code == 422
    bad = client.post("/products", json={"name": "", "price": -1, "currency": "XXX"})
    assert bad.status_code == 422 and len(bad.json()["details"]) == 4
