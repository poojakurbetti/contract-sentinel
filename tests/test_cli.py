"""The ``contractsentinel`` CLI: every subcommand and its exit codes (run in-process)."""

from __future__ import annotations

import json
import shlex
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest
import yaml

from contractsentinel import cli
from contractsentinel._server import BackgroundServer
from contractsentinel.broker import BrokerStore
from contractsentinel.cli import main

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_DIR = REPO_ROOT / "examples" / "demo"
CONTRACT = DEMO_DIR / "contracts" / "web-shop--product-service.yaml"
SPEC_V1 = DEMO_DIR / "openapi" / "product-service.v1.yaml"
SPEC_V2 = DEMO_DIR / "openapi" / "product-service.v2.yaml"

TINY = """\
contractsentinel: 1
consumer: tiny-consumer
provider: hello-service
interactions:
  - id: say-hello
    description: say hello
    request: {method: GET, path: /hello}
    response:
      status: 200
      body: {greeting: {$type: string, $example: hi}}
"""


def run(capsys: pytest.CaptureFixture[str], *argv: Any) -> tuple[int, str, str]:
    code = main([str(a) for a in argv])
    out, err = capsys.readouterr()
    return code, out, err


def python_cmd(code: str) -> str:
    return shlex.join([sys.executable, "-c", code])


@pytest.fixture()
def tiny(tmp_path: Path) -> Path:
    path = tmp_path / "tiny.yaml"
    path.write_text(TINY, encoding="utf-8")
    return path


# -- basics -------------------------------------------------------------------


def test_version_and_help(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "--version")
    assert code == 0 and "contractsentinel" in out
    code, out, _ = run(capsys, "--help")
    assert code == 0 and "can-i-deploy" in out and "Exit codes" in out


def test_usage_errors_exit_2(capsys: pytest.CaptureFixture[str]) -> None:
    assert run(capsys)[0] == 2
    assert run(capsys, "no-such-command")[0] == 2
    assert run(capsys, "openapi")[0] == 2
    assert run(capsys, "verify", CONTRACT)[0] == 2  # --base-url is required


def test_python_dash_m_entry_point() -> None:
    import os
    import subprocess

    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
    proc = subprocess.run(
        [sys.executable, "-m", "contractsentinel", "--version"], capture_output=True, text=True, cwd=REPO_ROOT, env=env
    )
    assert proc.returncode == 0, proc.stderr
    assert "contractsentinel" in proc.stdout


def test_main_module_runs_the_cli(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import runpy

    monkeypatch.setattr(sys, "argv", ["contractsentinel", "--version"])
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_module("contractsentinel", run_name="__main__")
    assert exit_info.value.code == 0
    assert "contractsentinel" in capsys.readouterr().out


# -- lint ---------------------------------------------------------------------


def test_lint_clean_contract(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "lint", CONTRACT)
    assert code == 0
    assert "✔" in out and "no problems" in out and "4 interactions" in out


def test_lint_directory_and_json(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "lint", CONTRACT.parent, "--format", "json")
    assert code == 0
    data = json.loads(out)
    assert data["ok"] is True and data["contracts"][0]["consumer"] == "web-shop"


def test_lint_problems_exit_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text(TINY.replace("{$type: string, $example: hi}", "{$type: integer, $example: hi}"), encoding="utf-8")
    code, out, _ = run(capsys, "lint", bad)
    assert code == 1
    assert "✘" in out and "$example" in out


def test_lint_typo_is_a_contract_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    typo = tmp_path / "typo.yaml"
    typo.write_text(TINY.replace("method: GET", "methd: GET"), encoding="utf-8")
    code, out, _ = run(capsys, "lint", typo)
    assert code == 2
    assert "cannot be loaded" in out and "did you mean 'method'" in out


def test_lint_missing_paths(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(capsys, "lint", tmp_path / "nope.yaml")
    assert code == 2 and "no such file" in err
    code, _, err = run(capsys, "lint", tmp_path)
    assert code == 2 and "no contract files" in err


# -- mock ---------------------------------------------------------------------


def test_mock_with_run_command_all_used(tiny: Path, capsys: pytest.CaptureFixture[str]) -> None:
    command = python_cmd(
        "import os, httpx; r = httpx.get(os.environ['CONTRACTSENTINEL_MOCK_URL'] + '/hello'); "
        "assert r.json() == {'greeting': 'hi'}, r.text"
    )
    code, out, err = run(capsys, "mock", tiny, "--port", "0", "--run", command)
    assert code == 0, out + err
    assert "say-hello" in err
    assert "OK" in out


def test_mock_unused_interaction_exit_1(tiny: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "mock", tiny, "--port", "0", "--run", python_cmd("pass"))
    assert code == 1
    assert "say-hello" in out


def test_mock_failing_command_exit_1(tiny: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(capsys, "mock", tiny, "--port", "0", "--run", python_cmd("raise SystemExit(3)"))
    assert code == 1
    assert "exited with code 3" in err


def test_mock_command_not_found(tiny: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(capsys, "mock", tiny, "--port", "0", "--run", "definitely-not-a-command-xyz")
    assert code == 2 and "command not found" in err
    code, _, err = run(capsys, "mock", tiny, "--port", "0", "--run", "   ")
    assert code == 2 and "needs a command" in err


def test_mock_until_interrupted(
    tiny: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "_wait_for_interrupt", lambda: None)
    code, out, err = run(capsys, "mock", tiny, "--port", "0", "--cors")
    assert code == 1  # nothing called the mock, so the interaction is unused
    assert "Ctrl-C" in err and "say-hello" in out


def test_wait_for_interrupt_stops_on_ctrl_c(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupt(seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.time, "sleep", interrupt)
    cli._wait_for_interrupt()
    assert "stopping" in capsys.readouterr().err
    with pytest.raises(KeyboardInterrupt):
        cli._raise_interrupt(15, None)


# -- verify -------------------------------------------------------------------


def test_verify_v1_passes_with_junit(provider_v1: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    junit = tmp_path / "reports" / "verify.xml"
    code, out, err = run(
        capsys,
        "verify",
        CONTRACT,
        "--base-url",
        provider_v1,
        "--state-url",
        f"{provider_v1}/_contract/state",
        "--message-url",
        f"{provider_v1}/_contract/messages",
        "--header",
        "X-Trace: cli-test",
        "--junit",
        junit,
    )
    assert code == 0, out + err
    suite = ET.parse(junit).getroot()
    assert suite.tag == "testsuite" and suite.get("failures") == "0" and int(suite.get("tests")) == 5


def test_verify_v2_fails_naming_the_field(provider_v2: str, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(
        capsys,
        "verify",
        CONTRACT,
        "--base-url",
        provider_v2,
        "--state-url",
        f"{provider_v2}/_contract/state",
        "--message-url",
        f"{provider_v2}/_contract/messages",
        "--format",
        "json",
    )
    assert code == 1
    data = json.loads(out)
    paths = [m["path"] for r in data["results"] for m in r["mismatches"]]
    assert "$.body.price" in paths


def test_verify_preflight_and_markdown(provider_v1: str, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = run(capsys, "verify", CONTRACT, "--base-url", provider_v1, "--format", "markdown")
    assert code == 1  # no state or message hook: interactions with states cannot pass
    assert "preflight:" in err
    assert "#" in out


def test_verify_several_contracts(provider_v1: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    folder = tmp_path / "contracts"
    folder.mkdir()
    text = CONTRACT.read_text(encoding="utf-8")
    (folder / "a.yaml").write_text(text, encoding="utf-8")
    (folder / "b.yaml").write_text(text.replace("consumer: web-shop", "consumer: mobile-app"), encoding="utf-8")
    junit = tmp_path / "all.xml"
    code, out, _ = run(
        capsys,
        "verify",
        folder,
        "--base-url",
        provider_v1,
        "--state-url",
        f"{provider_v1}/_contract/state",
        "--message-url",
        f"{provider_v1}/_contract/messages",
        "--format",
        "json",
        "--junit",
        junit,
    )
    assert code == 0
    data = json.loads(out)
    assert data["ok"] is True and len(data["reports"]) == 2
    root = ET.parse(junit).getroot()
    assert root.tag == "testsuites" and len(root) == 2


def test_verify_usage_errors(provider_v1: str, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(capsys, "verify", "--base-url", provider_v1)
    assert code == 2 and "CONTRACT" in err
    code, _, err = run(capsys, "verify", CONTRACT, "--base-url", provider_v1, "--publish")
    assert code == 2 and "--provider-version" in err
    code, _, err = run(capsys, "verify", CONTRACT, "--base-url", provider_v1, "--header", "no-colon")
    assert code == 2 and "Name: value" in err


def test_verify_publish_and_broker_flow(provider_v1: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "broker.db"
    hooks = ["--state-url", f"{provider_v1}/_contract/state", "--message-url", f"{provider_v1}/_contract/messages"]

    # nothing published yet: nothing to verify is not a failure
    code, _, err = run(capsys, "verify", "--provider", "product-service", "--broker", db, "--base-url", provider_v1)
    assert code == 0 and "no contracts" in err

    # ... and the reports a CI step asked for are still written
    junit = tmp_path / "none.xml"
    code, out, _ = run(capsys, "verify", "--provider", "product-service", "--broker", db, "--base-url", provider_v1,
                       "--format", "json", "--junit", junit)
    assert code == 0 and json.loads(out) == {"ok": True, "reports": []}
    assert ET.parse(junit).getroot().tag == "testsuites"

    assert run(capsys, "publish", CONTRACT, "--version", "1.0.0", "--branch", "main", "--broker", db)[0] == 0
    code, out, err = run(
        capsys,
        "verify",
        "--provider",
        "product-service",
        "--broker",
        db,
        "--base-url",
        provider_v1,
        *hooks,
        "--provider-version",
        "1.0.0",
        "--branch",
        "main",
        "--publish",
    )
    assert code == 0, out + err
    assert "verifying web-shop 1.0.0" in err and "published: product-service 1.0.0" in err

    # a local contract file can also publish its result
    code, _, err = run(
        capsys,
        "verify",
        CONTRACT,
        "--base-url",
        provider_v1,
        *hooks,
        "--provider-version",
        "1.0.1",
        "--publish",
        "--broker",
        db,
    )
    assert code == 0 and "published" in err


def test_verify_allow_pending(
    provider_v1: str, provider_v2: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A contract the provider has never passed is reported but does not fail its build, until it passes once."""
    db, junit = tmp_path / "broker.db", tmp_path / "pending.xml"

    def verify(url: str, version: str, *extra: Any) -> tuple[int, str, str]:
        return run(
            capsys, "verify", "--provider", "product-service", "--broker", db, "--base-url", url,
            "--state-url", f"{url}/_contract/state", "--message-url", f"{url}/_contract/messages",
            "--provider-version", version, "--publish", *extra,
        )  # fmt: skip

    def can_deploy(version: str) -> int:
        return run(capsys, "can-i-deploy", "product-service", version, "--to", "production", "--broker", db)[0]

    assert run(capsys, "publish", CONTRACT, "--version", "1.0.0", "--branch", "main", "--broker", db)[0] == 0
    assert run(capsys, "record-deployment", "web-shop", "1.0.0", "production", "--broker", db)[0] == 0

    assert verify(provider_v2, "2.0.0")[0] == 1  # opt-in: without the flag nothing changes

    code, out, err = verify(provider_v2, "2.0.1", "--allow-pending", "--junit", junit)
    assert code == 0 and "pending" in err and "→ failure" in err
    assert "Result: PENDING" in out and "product-service has never passed it" in out and "$.body.price" in out
    suite = ET.parse(junit).getroot()
    assert suite.get("failures") == "0" and suite.get("skipped") == "3"
    skipped = suite.find("testcase/skipped")
    assert skipped is not None and "pending contract" in skipped.get("message", "") and "[*].price: required" in (skipped.text or "")

    code, out, _ = verify(provider_v2, "2.0.1", "--allow-pending", "--format", "json")
    data = json.loads(out)
    assert code == 0 and data["pending"] is True and data["passed"] is False
    code, out, _ = verify(provider_v2, "2.0.1", "--allow-pending", "--format", "markdown")
    assert code == 0 and "🟡" in out and "PENDING" in out and "❌" not in out

    assert can_deploy("2.0.0") == can_deploy("2.0.1") == 1  # exit 0 above never means "safe to deploy"

    code, out, _ = verify(provider_v1, "1.0.0", "--allow-pending")  # the first pass
    assert code == 0 and "Result: PASS" in out and "This was a pending contract" in out
    assert can_deploy("1.0.0") == 0 and can_deploy("2.0.1") == 1

    code, out, _ = verify(provider_v2, "2.0.2", "--allow-pending", "--junit", junit)  # from now on failures count
    assert code == 1 and "Result: FAIL" in out and "pending" not in out
    assert ET.parse(junit).getroot().get("failures") == "3"


def test_allow_pending_does_not_excuse_a_provider_that_is_down(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db, junit = tmp_path / "broker.db", tmp_path / "junit.xml"
    path = tmp_path / "tiny.yaml"
    path.write_text(TINY, encoding="utf-8")
    assert run(capsys, "publish", path, "--version", "1", "--branch", "main", "--broker", db)[0] == 0
    code, out, _ = run(
        capsys, "verify", "--provider", "hello-service", "--broker", db, "--base-url", "http://127.0.0.1:9",
        "--allow-pending", "--junit", junit,
    )  # fmt: skip
    assert code == 1 and "Result: FAIL" in out and "could not be reached" in out
    assert ET.parse(junit).getroot().get("failures") != "0"


def test_allow_pending_with_several_contracts(provider_v1: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "broker.db"
    for consumer in ("a", "b"):
        path = tmp_path / f"{consumer}.yaml"
        path.write_text(TINY.replace("tiny-consumer", consumer), encoding="utf-8")
        assert run(capsys, "publish", path, "--version", "1", "--branch", "main", "--broker", db)[0] == 0
    args = ("verify", "--provider", "hello-service", "--broker", db, "--base-url", provider_v1, "--format", "json")
    code, out, _ = run(capsys, *args, "--allow-pending")
    assert code == 0 and json.loads(out)["ok"] is True
    with BrokerStore(db) as store:  # b passed once: its failure counts, a's still does not
        content_hash = next(c.content_hash for c in store.contracts_for_verification("hello-service") if c.consumer == "b")
        store.record_verification(
            provider="hello-service", provider_version="0", consumer="b", content_hash=content_hash, success=True
        )
    code, out, _ = run(capsys, *args, "--allow-pending")
    data = json.loads(out)
    assert code == 1 and data["ok"] is False
    assert {r["consumer"]: r["pending"] for r in data["reports"]} == {"a": True, "b": False}


def test_allow_pending_needs_the_broker(provider_v1: str, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(capsys, "verify", CONTRACT, "--base-url", provider_v1, "--allow-pending")
    assert code == 2 and "--allow-pending needs --provider" in err


# -- record -------------------------------------------------------------------


def test_record_from_har(har_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out_file = tmp_path / "out" / "recorded.yaml"
    code, out, _ = run(
        capsys,
        "record",
        "--har",
        har_file,
        "--consumer",
        "web-shop",
        "--provider",
        "product-service",
        "--out",
        out_file,
    )
    assert code == 0
    assert "wrote" in out
    contract = yaml.safe_load(out_file.read_text(encoding="utf-8"))
    assert contract["consumer"] == "web-shop" and contract["interactions"]


def test_record_har_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    args = ["--consumer", "c", "--provider", "p", "--out", tmp_path / "x.yaml"]
    code, _, err = run(capsys, "record", "--har", tmp_path / "missing.har", *args)
    assert code == 2 and "no such HAR file" in err
    broken = tmp_path / "broken.har"
    broken.write_text('{"log": {}}', encoding="utf-8")
    code, _, err = run(capsys, "record", "--har", broken, *args)
    assert code == 2 and "HAR" in err


def test_record_through_proxy(provider_v1: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out_file = tmp_path / "proxy.yaml"
    command = python_cmd(
        "import os, httpx; base = os.environ['CONTRACTSENTINEL_PROXY_URL']; "
        "httpx.get(base + '/products/10').raise_for_status(); "
        "httpx.get(base + '/products', params={'category': 'lighting'}).raise_for_status()"
    )
    code, out, err = run(
        capsys,
        "record",
        "--upstream",
        provider_v1,
        "--consumer",
        "web-shop",
        "--provider",
        "product-service",
        "--out",
        out_file,
        "--port",
        "0",
        "--run",
        command,
    )
    assert code == 0, out + err
    contract = yaml.safe_load(out_file.read_text(encoding="utf-8"))
    assert len(contract["interactions"]) == 2


def test_record_proxy_failing_command(provider_v1: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    command = python_cmd(
        "import os, httpx; httpx.get(os.environ['CONTRACTSENTINEL_PROXY_URL'] + '/products/10'); raise SystemExit(4)"
    )
    code, _, err = run(
        capsys,
        "record",
        "--upstream",
        provider_v1,
        "--consumer",
        "c",
        "--provider",
        "p",
        "--out",
        tmp_path / "x.yaml",
        "--port",
        "0",
        "--run",
        command,
    )
    assert code == 1 and "exited with code 4" in err
    assert (tmp_path / "x.yaml").exists()


def test_record_proxy_without_traffic(
    provider_v1: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "_wait_for_interrupt", lambda: None)
    code, _, err = run(
        capsys,
        "record",
        "--upstream",
        provider_v1,
        "--consumer",
        "c",
        "--provider",
        "p",
        "--out",
        tmp_path / "x.yaml",
        "--port",
        "0",
    )
    assert code == 1 and "nothing was recorded" in err
    assert not (tmp_path / "x.yaml").exists()


# -- openapi ------------------------------------------------------------------


def test_openapi_check(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    junit = tmp_path / "compat.xml"
    code, out, _ = run(capsys, "openapi", "check", CONTRACT, SPEC_V1, "--junit", junit)
    assert code == 0, out
    assert junit.exists()
    code, out, _ = run(capsys, "openapi", "check", CONTRACT, SPEC_V2, "--format", "json")
    assert code == 1
    assert json.loads(out)["findings"]


def test_openapi_check_bad_inputs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(capsys, "openapi", "check", CONTRACT, tmp_path / "missing.yaml")
    assert code == 2 and "no such OpenAPI file" in err
    not_openapi = tmp_path / "not-openapi.yaml"
    not_openapi.write_text("swagger: '2.0'\n", encoding="utf-8")
    code, _, err = run(capsys, "openapi", "check", CONTRACT, not_openapi)
    assert code == 2 and "OpenAPI" in err


def test_openapi_drift(provider_v1: str, provider_v2: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "openapi", "drift", SPEC_V1, "--base-url", provider_v1, "--header", "X-Env: test")
    assert code == 0, out
    junit = tmp_path / "drift.xml"
    code, out, _ = run(
        capsys, "openapi", "drift", SPEC_V1, "--base-url", provider_v2, "--format", "markdown", "--junit", junit
    )
    assert code == 1
    assert junit.exists()


def test_openapi_generate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out_file = tmp_path / "generated.yaml"
    code, out, err = run(
        capsys,
        "openapi",
        "generate",
        SPEC_V1,
        "--consumer",
        "web-shop",
        "--provider",
        "product-service",
        "--operation",
        "getProduct",
        "--out",
        out_file,
    )
    assert code == 0, err
    assert "wrote" in out and "Tip" in err
    assert yaml.safe_load(out_file.read_text(encoding="utf-8"))["interactions"]


def test_openapi_generate_unknown_operation(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, _ = run(
        capsys,
        "openapi",
        "generate",
        SPEC_V1,
        "--consumer",
        "c",
        "--provider",
        "p",
        "--operation",
        "noSuchOperation",
        "--out",
        tmp_path / "x.yaml",
    )
    assert code == 2


# -- diff ---------------------------------------------------------------------


def test_diff_with_contracts_blocks(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "diff", SPEC_V1, SPEC_V2, "--contracts", CONTRACT)
    assert code == 1
    assert "price" in out
    code, out, _ = run(capsys, "diff", SPEC_V1, SPEC_V2, "--contracts", CONTRACT, "--format", "json")
    assert code == 1 and json.loads(out)["blocking"]


def test_diff_without_contracts_fails_safe(capsys: pytest.CaptureFixture[str]) -> None:
    # With no consumer contracts every breaking change counts.
    code, out, _ = run(capsys, "diff", SPEC_V1, SPEC_V2)
    assert code == 1 and "no consumer contracts" in out
    assert run(capsys, "diff", SPEC_V1, SPEC_V1, "--format", "markdown")[0] == 0


def test_diff_fail_on_breaking(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # A consumer that only uses the 404 is not blocked by v2, unless --fail-on-breaking is set.
    contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
    contract["interactions"] = [i for i in contract["interactions"] if i["id"] == "get-missing-product"]
    contract.pop("messages")
    narrow = tmp_path / "narrow.yaml"
    narrow.write_text(yaml.safe_dump(contract), encoding="utf-8")
    assert run(capsys, "diff", SPEC_V1, SPEC_V2, "--contracts", narrow)[0] == 0
    assert run(capsys, "diff", SPEC_V1, SPEC_V2, "--contracts", narrow, "--fail-on-breaking")[0] == 1


def test_diff_with_broker_contracts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "broker.db"
    assert run(capsys, "publish", CONTRACT, "--version", "1.0.0", "--branch", "main", "--broker", db)[0] == 0
    assert run(capsys, "diff", SPEC_V1, SPEC_V2, "--provider", "product-service", "--broker", db)[0] == 1
    code, _, err = run(capsys, "diff", SPEC_V1, SPEC_V2, "--broker", db)
    assert code == 2 and "--provider" in err


# -- broker workflow ------------------------------------------------------------


def test_broker_workflow_can_i_deploy(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "broker.db"
    code, out, _ = run(capsys, "publish", CONTRACT, "--version", "1.0.0", "--branch", "main", "--broker", db)
    assert code == 0 and "published web-shop 1.0.0 (branch main)" in out
    code, out, _ = run(
        capsys,
        "publish-spec",
        SPEC_V1,
        "--provider",
        "product-service",
        "--version",
        "1.0.0",
        "--branch",
        "main",
        "--broker",
        db,
    )
    assert code == 0 and "published OpenAPI" in out
    code, out, _ = run(capsys, "record-deployment", "product-service", "1.0.0", "production", "--broker", db)
    assert code == 0 and "production" in out

    # Never verified. The OpenAPI covers the HTTP interactions but not the message, so: NO.
    code, out, _ = run(capsys, "can-i-deploy", "web-shop", "1.0.0", "--to", "production", "--broker", db)
    assert code == 1 and "product-price-changed" in out

    # An HTTP-only contract is covered by the published OpenAPI (bi-directional): YES.
    http_only = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
    http_only.pop("messages")
    http_file = tmp_path / "http-only.yaml"
    http_file.write_text(yaml.safe_dump(http_only), encoding="utf-8")
    assert run(capsys, "publish", http_file, "--version", "1.1.0", "--broker", db)[0] == 0
    code, out, _ = run(capsys, "can-i-deploy", "web-shop", "1.1.0", "--to", "production", "--broker", db)
    assert code == 0, out
    code, out, _ = run(
        capsys, "can-i-deploy", "web-shop", "9.9.9", "--to", "production", "--broker", db, "--format", "json"
    )
    assert code == 1 and json.loads(out)["ok"] is False


def test_broker_serve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import uvicorn

    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append(kwargs))
    code, _, err = run(capsys, "broker", "serve", "--db", tmp_path / "b" / "broker.db", "--port", "9393")
    assert code == 0 and calls[0]["port"] == 9393 and "auth: none" in err
    code, _, err = run(capsys, "broker", "serve", "--db", tmp_path / "broker.db", "--host", "0.0.0.0")
    assert code == 0 and "warning" in err
    code, _, err = run(capsys, "broker", "serve", "--db", tmp_path / "broker.db", "--token", "s3cret")
    assert code == 0 and "bearer token" in err


# -- pact -----------------------------------------------------------------------


def test_pact_export_and_import(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pact_file = tmp_path / "pact.json"
    code, out, err = run(capsys, "pact", "export", CONTRACT, "--out", pact_file)
    assert code == 0 and "Pact 3.0.0" in out
    assert "warning:" in err and "cannot be expressed" in err
    assert json.loads(pact_file.read_text(encoding="utf-8"))["consumer"]["name"] == "web-shop"

    back = tmp_path / "back.yaml"
    code, out, _ = run(capsys, "pact", "import", pact_file, "--out", back)
    assert code == 0 and "wrote" in out
    assert yaml.safe_load(back.read_text(encoding="utf-8"))["provider"] == "product-service"


def test_pact_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(capsys, "pact", "import", tmp_path / "missing.json", "--out", tmp_path / "x.yaml")
    assert code == 2 and "no such Pact file" in err
    bad = tmp_path / "bad.json"
    bad.write_text("[1, 2, 3]", encoding="utf-8")
    assert run(capsys, "pact", "import", bad, "--out", tmp_path / "x.yaml")[0] == 2
    folder = tmp_path / "two"
    folder.mkdir()
    for name in ("a.yaml", "b.yaml"):
        (folder / name).write_text(CONTRACT.read_text(encoding="utf-8"), encoding="utf-8")
    code, _, err = run(capsys, "pact", "export", folder, "--out", tmp_path / "x.json")
    assert code == 2 and "one contract" in err


# -- schema, mcp ------------------------------------------------------------------


def test_schema(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "schema")
    assert code == 0 and json.loads(out)["$schema"].startswith("https://json-schema.org/")
    target = tmp_path / "contract.schema.json"
    code, out, _ = run(capsys, "schema", "--out", target)
    assert code == 0 and json.loads(target.read_text(encoding="utf-8"))["title"]


def test_mcp_subcommand_starts_the_server(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from contractsentinel import mcp_server

    started: list[bool] = []
    monkeypatch.setattr(mcp_server, "main", lambda: started.append(True))
    assert run(capsys, "mcp")[0] == 0
    assert started == [True]


# -- doctor -------------------------------------------------------------------------


def test_doctor_all_good(provider_v1: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "broker.db"
    assert run(capsys, "publish", CONTRACT, "--version", "1.0.0", "--broker", db)[0] == 0
    code, out, _ = run(
        capsys,
        "doctor",
        "--contract",
        CONTRACT,
        "--openapi",
        SPEC_V1,
        "--broker",
        db,
        "--base-url",
        provider_v1,
        "--state-url",
        f"{provider_v1}/_contract/state",
        "--message-url",
        f"{provider_v1}/_contract/messages",
    )
    assert code == 0, out
    assert "All checks passed." in out and "✘" not in out
    assert "lint clean" in out and "pacticipant" in out


def test_doctor_reports_problems_with_fixes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    dead = "http://127.0.0.1:9"
    code, out, _ = run(
        capsys,
        "doctor",
        "--contract",
        tmp_path / "missing.yaml",
        "--openapi",
        tmp_path / "missing-spec.yaml",
        "--broker",
        dead,
        "--base-url",
        dead,
        "--state-url",
        f"{dead}/_contract/state",
        "--timeout",
        "1",
    )
    assert code == 1
    assert out.count("✘") == 5 and out.count("fix:") == 5
    assert "problems found" in out


def test_doctor_bad_contract_and_hook(provider_v1: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    typo = tmp_path / "typo.yaml"
    typo.write_text(TINY.replace("method: GET", "methd: GET"), encoding="utf-8")
    lint_problem = tmp_path / "lint.yaml"
    lint_problem.write_text(
        TINY.replace("$type: string, $example: hi", "$type: integer, $example: hi"), encoding="utf-8"
    )
    code, out, _ = run(
        capsys, "doctor", "--contract", typo, "--state-url", f"{provider_v1}/no-hook-here", "--format", "json"
    )
    assert code == 1
    checks = {c["name"].split(" ")[0]: c for c in json.loads(out)["checks"]}
    assert "did you mean" in checks["contract"]["detail"]
    assert "no state hook" in checks["state"]["detail"]

    code, out, _ = run(capsys, "doctor", "--contract", lint_problem, "--base-url", provider_v1, "--format", "markdown")
    assert code == 1 and "❌" in out and "verification preflight" in out


def test_doctor_broker_variants(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from contractsentinel.broker import BrokerStore, create_broker_app

    code, out, _ = run(capsys, "doctor", "--broker", tmp_path / "new.db")
    assert code == 0 and "created on the first publish" in out
    assert not (tmp_path / "new.db").exists()

    with (
        BrokerStore(tmp_path / "remote.db") as store,
        BackgroundServer(create_broker_app(store, token="t0ken")) as server,
    ):
        code, out, _ = run(capsys, "doctor", "--broker", server.url, "--token", "t0ken")
        assert code == 0, out
        code, out, _ = run(capsys, "doctor", "--broker", server.url, "--token", "wrong")
        assert code == 1 and "token" in out
        code, out, _ = run(capsys, "doctor", "--broker", server.url + "/nope")
        assert code == 1 and "HTTP" in out


def test_doctor_state_hook_server_error(capsys: pytest.CaptureFixture[str]) -> None:
    from starlette.applications import Starlette
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route

    async def boom(request: Any) -> PlainTextResponse:
        return PlainTextResponse("boom", status_code=500)

    with BackgroundServer(Starlette(routes=[Route("/state", boom, methods=["POST"])])) as server:
        code, out, _ = run(capsys, "doctor", "--state-url", f"{server.url}/state")
    assert code == 1 and "HTTP 500" in out


def test_doctor_missing_dependency(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(cli, "_DEPENDENCIES", (("no_such_module_xyz", "no-such-package"),))
    code, out, _ = run(capsys, "doctor")
    assert code == 1 and "missing: no-such-package" in out


# -- error handling ------------------------------------------------------------------


def test_unexpected_errors_are_reported(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def crash(args: Any) -> int:
        raise RuntimeError("kaboom")

    monkeypatch.setattr(cli, "cmd_schema", crash)
    code, _, err = run(capsys, "schema")
    assert code == 2 and "RuntimeError: kaboom" in err and "CONTRACTSENTINEL_DEBUG" in err

    monkeypatch.setenv("CONTRACTSENTINEL_DEBUG", "1")
    with pytest.raises(RuntimeError):
        main(["schema"])


def test_keyboard_interrupt(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def interrupted(args: Any) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "cmd_schema", interrupted)
    assert run(capsys, "schema")[0] == 130


def test_safe_console_replaces_unencodable_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="ascii")
    monkeypatch.setattr(sys, "stdout", stream)
    cli._safe_console()
    print("✔ done")
    stream.flush()
    assert raw.getvalue() == b"? done\n"


def test_report_ok_helper() -> None:
    class Plain:
        pass

    assert cli._report_ok(Plain()) is True
    assert cli._get({"a": 1}, "a") == 1 and cli._get(Plain(), "a", 2) == 2
