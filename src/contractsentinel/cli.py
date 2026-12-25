"""The ``contractsentinel`` command line.

Every subcommand uses the same exit codes, so CI pipelines can rely on them:

* ``0``: success;
* ``1``: a check failed (verification, compatibility, drift, a blocking diff,
  can't deploy, unused mock interactions, lint problems, doctor problems);
* ``2``: usage error, or an input that cannot be read (bad contract, bad spec,
  missing file, unreachable broker).

Run ``contractsentinel <command> --help`` for the options of each command.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import __version__

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
FORMATS = ("text", "json", "markdown")
CONTRACT_SUFFIXES = (".yaml", ".yml", ".json")


class CLIError(Exception):
    """A usage or input problem. Printed as ``error: ...``; exit code 2."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _err(message: str) -> None:
    print(message, file=sys.stderr)


def _contract_files(path: str | Path) -> list[Path]:
    path = Path(path)
    if path.is_dir():
        from .contract import is_contract_file

        files = sorted(
            p for p in path.iterdir() if p.is_file() and p.suffix in CONTRACT_SUFFIXES and is_contract_file(p)
        )  # shared $ref fragments (no consumer/provider) are skipped
        if not files:
            raise CLIError(f"no contract files ({', '.join(CONTRACT_SUFFIXES)}) in directory {path}")
        return files
    if not path.exists():
        raise CLIError(f"no such file or directory: {path}")
    return [path]


def _load_contracts(paths: Sequence[str | Path]) -> list[Any]:
    """Load contracts from files and directories; errors name the file."""
    from .contract import Contract, ContractError

    contracts = []
    for path in paths:
        for file in _contract_files(path):
            try:
                contracts.append(Contract.load(file))
            except ContractError as exc:
                raise CLIError(f"{file}: {exc}") from exc
            except UnicodeDecodeError as exc:
                raise CLIError(f"{file}: not a text file ({exc.reason})") from exc
    return contracts


def _load_spec(source: str) -> dict[str, Any]:
    from .openapi import load_spec

    if not Path(source).exists():
        raise CLIError(f"no such OpenAPI file: {source}")
    try:
        return load_spec(Path(source))
    except Exception as exc:  # any parse/validation problem is an input error
        raise CLIError(f"{source}: not a usable OpenAPI 3 document: {exc}") from exc


def _parse_headers(values: Sequence[str] | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    for value in values or []:
        name, sep, rest = value.partition(":")
        if not sep or not name.strip():
            raise CLIError(f"--header must look like 'Name: value', got {value!r}")
        headers[name.strip()] = rest.strip()
    return headers


_opened_brokers: list[Any] = []


def _open_broker(target: str | None, token: str | None = None) -> Any:
    """Open a broker (URL or SQLite file); ``main`` closes it when the command ends."""
    from .broker import open_broker

    broker = open_broker(target, token)
    _opened_brokers.append(broker)
    return broker


def _close_brokers() -> None:
    while _opened_brokers:
        broker = _opened_brokers.pop()
        with contextlib.suppress(Exception):
            broker.close()


def _report_ok(report: Any) -> bool:
    for name in ("ok", "passed", "compatible"):
        value = getattr(report, name, None)
        if isinstance(value, bool):
            return value
    return True


def _emit(reports: Sequence[Any], fmt: str) -> None:
    """Print reports as text, markdown or JSON (one object, or ``{ok, reports}`` for several)."""
    if fmt == "json":
        if len(reports) == 1:
            data: Any = reports[0].to_dict()
        else:
            data = {"ok": all(_report_ok(r) for r in reports), "reports": [r.to_dict() for r in reports]}
        print(json.dumps(data, indent=2, default=str))
    elif fmt == "markdown":
        print("\n\n".join(r.to_markdown() for r in reports))
    else:
        print("\n\n".join(r.to_text() for r in reports))


def _write_junit(path: str, reports: Sequence[Any]) -> None:
    documents = [r.to_junit_xml() for r in reports]
    if len(documents) == 1:
        text = documents[0]
    else:
        suites = [doc.split("?>", 1)[-1].strip() for doc in documents]
        text = '<?xml version="1.0" encoding="UTF-8"?>\n<testsuites>\n' + "\n".join(suites) + "\n</testsuites>\n"
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _err(f"JUnit report written to {target}")


def _write_text(path: str, text: str) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def _raise_interrupt(signum: int, frame: Any) -> None:
    raise KeyboardInterrupt


def _wait_for_interrupt() -> None:
    """Block until Ctrl-C or SIGTERM (``docker stop``, process managers)."""
    with contextlib.suppress(ValueError, OSError, AttributeError):  # not the main thread / no SIGTERM
        signal.signal(signal.SIGTERM, _raise_interrupt)
    with contextlib.suppress(KeyboardInterrupt):
        while True:
            time.sleep(0.5)
    _err("\nstopping...")


def _run_command(command: str, extra_env: dict[str, str]) -> int:
    """Run ``command`` (no shell) with extra environment variables; return its exit code."""
    argv = shlex.split(command, posix=os.name != "nt")
    if not argv:
        raise CLIError("--run needs a command")
    _err(f"$ {command}")
    try:
        return subprocess.run(argv, env={**os.environ, **extra_env}, check=False).returncode
    except FileNotFoundError as exc:
        raise CLIError(f"command not found: {argv[0]}") from exc


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_lint(args: argparse.Namespace) -> int:
    from .contract import Contract, ContractError, lint_file

    results: list[dict[str, Any]] = []
    for path in args.contracts:
        for file in _contract_files(path):
            entry: dict[str, Any] = {"file": str(file), "error": None, "problems": lint_file(file)}
            try:
                contract = Contract.load(file)
            except (ContractError, OSError, UnicodeDecodeError) as exc:
                entry["error"] = str(exc)
            else:
                entry.update(
                    consumer=contract.consumer,
                    provider=contract.provider,
                    interactions=len(contract.interactions),
                    messages=len(contract.messages),
                )
            entry["ok"] = entry["error"] is None and not entry["problems"]
            results.append(entry)

    if args.format == "json":
        print(json.dumps({"ok": all(r["ok"] for r in results), "contracts": results}, indent=2))
    else:
        for r in results:
            if r["error"]:
                print(f"✘ {r['file']}: cannot be loaded")
            elif r["problems"]:
                print(f"✘ {r['file']} ({_who(r)}): {_plural(len(r['problems']), 'problem')}")
            else:
                print(f"✔ {r['file']} ({_who(r)}): no problems")
            for problem in r["problems"] or ([r["error"]] if r["error"] else []):
                print(f"    - {problem}")
    if any(r["error"] for r in results):
        return EXIT_USAGE
    return EXIT_OK if all(r["ok"] for r in results) else EXIT_FAILED


def _who(entry: dict[str, Any]) -> str:
    return (
        f"{entry['consumer']} → {entry['provider']}, {_plural(entry['interactions'], 'interaction')}, "
        f"{_plural(entry['messages'], 'message')}"
    )


def cmd_mock(args: argparse.Namespace) -> int:
    from .mock_server import MockServer

    contracts = _load_contracts(args.contracts)
    server = MockServer(contracts, port=args.port or None, host=args.host, cors=args.cors)
    command_code = 0
    with server:
        _err(f"ContractSentinel mock on {server.url}")
        for contract in contracts:
            _err(f"  {contract.consumer} → {contract.provider}:")
            for interaction in contract.interactions:
                request = interaction.request
                _err(
                    f"    {request.method:<6} {request.example_path:<30} → {interaction.response.status}  ({interaction.id})"
                )
        _err(f"  admin: {server.url}/__contractsentinel/report")
        if args.run:
            command_code = _run_command(args.run, {"CONTRACTSENTINEL_MOCK_URL": server.url})
        else:
            _err("Press Ctrl-C to stop.")
            _wait_for_interrupt()
        report = server.report()
    print(report.to_text())
    if command_code != 0:
        _err(f"command exited with code {command_code}")
        return EXIT_FAILED
    return EXIT_OK if report.ok else EXIT_FAILED


def cmd_verify(args: argparse.Namespace) -> int:
    from .verifier import ProviderVerifier

    headers = _parse_headers(args.header)
    if args.publish and not args.provider_version:
        raise CLIError("--publish needs --provider-version (and usually --branch)")
    if args.allow_pending and (args.contract or not args.provider):
        raise CLIError("--allow-pending needs --provider NAME (with --broker TARGET): the broker knows what is pending")
    broker = None
    targets: list[tuple[Any, str, bool]] = []  # (contract, content hash, pending)
    if args.contract:
        targets = [(c, c.content_hash(), False) for c in _load_contracts([args.contract])]
    elif args.provider:
        broker = _open_broker(args.broker, args.token)
        branches = tuple(args.consumer_branch or ["main"])
        for item in broker.contracts_for_verification(args.provider, branches):
            pending = args.allow_pending and item.pending
            reasons = [*item.reasons, *(["pending"] if pending else [])]
            _err(f"verifying {item.consumer} {item.version} ({'; '.join(reasons)})")
            targets.append((item.contract, item.content_hash, pending))
        if not targets:
            _err(f"warning: the broker has no contracts for provider {args.provider!r} on {', '.join(branches)}")
            if args.format == "json":  # scripts and CI steps still get the output they asked for
                _emit([], args.format)
            if args.junit:
                _write_junit(args.junit, [])
            return EXIT_OK
    else:
        raise CLIError("give a CONTRACT file, or --provider NAME (with --broker TARGET) to fetch contracts")

    verifier = ProviderVerifier(
        args.base_url,
        state_url=args.state_url,
        message_url=args.message_url,
        strict=args.strict,
        timeout=args.timeout,
        extra_headers=headers or None,
        provider_version=args.provider_version,
    )
    reports = []
    for contract, _, pending in targets:
        for problem in verifier.preflight(contract):
            _err(f"preflight: {problem}")
        report = verifier.verify(contract)
        report.pending = pending
        reports.append(report)

    if args.publish:
        broker = broker or _open_broker(args.broker, args.token)
        for (contract, content_hash, _), report in zip(targets, reports, strict=True):
            broker.record_verification(
                provider=contract.provider,
                provider_version=args.provider_version,
                consumer=contract.consumer,
                content_hash=content_hash,
                success=report.passed,
                results=report.to_dict(),
                branch=args.branch,
            )
            outcome = "success" if report.passed else "failure"
            _err(f"published: {contract.provider} {args.provider_version} verified {contract.consumer} → {outcome}")

    _emit(reports, args.format)
    if args.junit:
        _write_junit(args.junit, reports)
    if any(r.pending and r.passed for r in reports) and not args.publish:
        _err("note: a pending contract passed, but stays pending until a passing result is recorded with --publish")
    return EXIT_OK if all(r.ok for r in reports) else EXIT_FAILED


def cmd_record(args: argparse.Namespace) -> int:
    code = 0
    if args.har:
        from .recorder import record_from_har

        if not Path(args.har).exists():
            raise CLIError(f"no such HAR file: {args.har}")
        try:
            contract = record_from_har(Path(args.har), args.consumer, args.provider, base_url=args.base_url)
        except (ValueError, KeyError, TypeError) as exc:
            raise CLIError(f"{args.har}: not a usable HAR file: {exc}") from exc
    else:
        from ._server import BackgroundServer
        from .recorder import RecordingProxy

        proxy = RecordingProxy(args.upstream, args.consumer, args.provider)
        with BackgroundServer(proxy.app, port=args.port or None) as server:
            _err(f"recording proxy on {server.url} → {args.upstream}")
            if args.run:
                code = _run_command(args.run, {"CONTRACTSENTINEL_PROXY_URL": server.url})
            else:
                _err("Point the consumer at the proxy, then press Ctrl-C to write the contract.")
                _wait_for_interrupt()
        if not proxy.exchanges:
            _err("nothing was recorded, so no contract was written")
            return EXIT_FAILED
        contract = proxy.build_contract()
    if not contract.interactions and not contract.messages:
        _err("nothing was recorded, so no contract was written")
        return EXIT_FAILED
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    contract.dump(args.out)
    print(
        f"wrote {args.out}: {contract.consumer} → {contract.provider}, {_plural(len(contract.interactions), 'interaction')}"
    )
    for problem in contract.lint():
        _err(f"lint: {problem}")
    for warning in contract.metadata.get("recording_warnings") or []:
        _err(f"warning: {warning}")
    if code != 0:
        _err(f"command exited with code {code}")
        return EXIT_FAILED
    return EXIT_OK


def cmd_openapi_check(args: argparse.Namespace) -> int:
    from .openapi import check_compatibility

    contracts = _load_contracts([args.contract])
    spec = _load_spec(args.spec)
    reports = [check_compatibility(c, spec) for c in contracts]
    _emit(reports, args.format)
    if args.junit:
        _write_junit(args.junit, reports)
    return EXIT_OK if all(r.compatible for r in reports) else EXIT_FAILED


def cmd_openapi_drift(args: argparse.Namespace) -> int:
    from .openapi import drift_check

    spec = _load_spec(args.spec)
    report = drift_check(
        spec,
        args.base_url,
        headers=_parse_headers(args.header) or None,
        include_unsafe=args.include_unsafe,
        timeout=args.timeout,
    )
    _emit([report], args.format)
    if args.junit:
        _write_junit(args.junit, [report])
    return EXIT_OK if report.ok else EXIT_FAILED


def cmd_openapi_generate(args: argparse.Namespace) -> int:
    from .openapi import contract_from_openapi

    spec = _load_spec(args.spec)
    contract = contract_from_openapi(spec, args.consumer, args.provider, operation_ids=args.operation or None)
    if not contract.interactions:
        raise CLIError("no operations matched, so no contract was written")
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    contract.dump(args.out)
    print(
        f"wrote {args.out}: {contract.consumer} → {contract.provider}, {_plural(len(contract.interactions), 'interaction')}"
    )
    for problem in contract.lint():
        _err(f"lint: {problem}")
    _err("Tip: delete the fields your consumer does not read, so the provider stays free to change them.")
    return EXIT_OK


def cmd_diff(args: argparse.Namespace) -> int:
    from .diff import analyse

    old, new = _load_spec(args.old), _load_spec(args.new)
    contracts = _load_contracts(args.contracts) if args.contracts else []
    if args.provider:
        broker = _open_broker(args.broker, args.token)
        contracts += [item.contract for item in broker.contracts_for_verification(args.provider, ("main",))]
    elif args.broker:
        raise CLIError("--broker needs --provider NAME to know which contracts to load")
    report = analyse(old, new, contracts or None)
    _emit([report], args.format)
    if not report.ok or (args.fail_on_breaking and report.breaking):
        return EXIT_FAILED
    return EXIT_OK


def cmd_broker_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .broker import BrokerStore, WebhookSender, create_broker_app

    urls = [*(args.webhook or []), *os.environ.get("CONTRACTSENTINEL_WEBHOOKS", "").split()]
    secret = os.environ.get("CONTRACTSENTINEL_WEBHOOK_SECRET") or None
    try:
        webhooks = WebhookSender(urls, secret=secret) if urls else None
    except ValueError as exc:
        raise CLIError(str(exc)) from exc
    db = Path(args.db)
    db.parent.mkdir(parents=True, exist_ok=True)
    token = args.token or os.environ.get("CONTRACTSENTINEL_BROKER_TOKEN") or None
    _err(
        f"ContractSentinel broker on http://{args.host}:{args.port}  (database: {db}, auth: {'bearer token' if token else 'none'})"
    )
    if webhooks:
        _err(f"webhooks ({'signed' if secret else 'not signed'}): {', '.join(webhooks.names)}")
    if args.host not in ("127.0.0.1", "localhost", "::1") and not token:
        _err("warning: listening on a non-local address without --token; anyone who can reach it can publish results")
    with BrokerStore(db) as store:
        uvicorn.run(create_broker_app(store, token=token, webhooks=webhooks), host=args.host, port=args.port, log_level="info")
    return EXIT_OK


def cmd_publish(args: argparse.Namespace) -> int:
    contracts = _load_contracts([args.contract])
    broker = _open_broker(args.broker, args.token)
    for contract in contracts:
        result = broker.publish_contract(contract, args.version, branch=args.branch)
        content_hash = str(_get(result, "content_hash", contract.content_hash()))
        branch = f" (branch {args.branch})" if args.branch else ""
        print(
            f"published {contract.consumer} {args.version}{branch} → {contract.provider}, content hash {content_hash[:12]}"
        )
    return EXIT_OK


def cmd_publish_spec(args: argparse.Namespace) -> int:
    spec = _load_spec(args.spec)
    broker = _open_broker(args.broker, args.token)
    broker.publish_spec(args.provider, args.version, spec, branch=args.branch)
    branch = f" (branch {args.branch})" if args.branch else ""
    print(f"published OpenAPI for {args.provider} {args.version}{branch}")
    return EXIT_OK


def cmd_record_deployment(args: argparse.Namespace) -> int:
    broker = _open_broker(args.broker, args.token)
    broker.record_deployment(args.pacticipant, args.version, args.environment)
    print(f"recorded deployment: {args.pacticipant} {args.version} → {args.environment}")
    return EXIT_OK


def cmd_can_i_deploy(args: argparse.Namespace) -> int:
    broker = _open_broker(args.broker, args.token)
    decision = broker.can_i_deploy(args.pacticipant, args.version, args.to)
    _emit([decision], args.format)
    return EXIT_OK if decision.ok else EXIT_FAILED


def cmd_pact_import(args: argparse.Namespace) -> int:
    from .pact import import_pact

    if not Path(args.pact_file).exists():
        raise CLIError(f"no such Pact file: {args.pact_file}")
    try:
        contract, warnings = import_pact(Path(args.pact_file))
    except (ValueError, KeyError, TypeError) as exc:
        raise CLIError(f"{args.pact_file}: not a usable Pact file: {exc}") from exc
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    contract.dump(args.out)
    print(
        f"wrote {args.out}: {contract.consumer} → {contract.provider}, "
        f"{_plural(len(contract.interactions), 'interaction')}, {_plural(len(contract.messages), 'message')}"
    )
    for warning in warnings:
        _err(f"warning: {warning}")
    return EXIT_OK


def cmd_pact_export(args: argparse.Namespace) -> int:
    from .pact import export_pact

    contracts = _load_contracts([args.contract])
    if len(contracts) != 1:
        raise CLIError("pact export takes one contract file")
    pact, warnings = export_pact(contracts[0], spec_version=args.pact_version)
    _write_text(args.out, json.dumps(pact, indent=2) + "\n")
    print(f"wrote {args.out} (Pact {args.pact_version})")
    for warning in warnings:
        _err(f"warning: {warning}")
    if warnings:
        _err(f"{_plural(len(warnings), 'detail')} of the contract cannot be expressed in Pact (listed above).")
    return EXIT_OK


def cmd_schema(args: argparse.Namespace) -> int:
    from .schema import contract_json_schema

    text = json.dumps(contract_json_schema(), indent=2) + "\n"
    if args.out:
        print(f"wrote {_write_text(args.out, text)}")
    else:
        sys.stdout.write(text)
    return EXIT_OK


def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp_server import main as mcp_main

    mcp_main()
    return EXIT_OK


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


@dataclass
class Check:
    """One line of the doctor checklist."""

    name: str
    ok: bool
    detail: str
    fix: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail, "fix": self.fix}


@dataclass
class DoctorReport:
    checks: list[Check] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)

    def add(self, name: str, ok: bool, detail: str, fix: str = "") -> None:
        self.checks.append(Check(name, ok, detail, "" if ok else fix))

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "checks": [c.to_dict() for c in self.checks]}

    def to_text(self) -> str:
        lines = ["ContractSentinel doctor"]
        for check in self.checks:
            lines.append(f"  {'✔' if check.ok else '✘'} {check.name}: {check.detail}")
            if check.fix:
                lines.append(f"      fix: {check.fix}")
        problems = sum(1 for c in self.checks if not c.ok)
        lines.append("All checks passed." if not problems else f"{_plural(problems, 'problem')} found.")
        return "\n".join(lines)

    def to_markdown(self) -> str:
        lines = ["## ContractSentinel doctor", "", "| | Check | Detail | Fix |", "|---|---|---|---|"]
        for c in self.checks:
            lines.append(f"| {'✅' if c.ok else '❌'} | {c.name} | {c.detail} | {c.fix} |")
        return "\n".join(lines)


_DEPENDENCIES = (
    ("yaml", "pyyaml"),
    ("httpx", "httpx"),
    ("starlette", "starlette"),
    ("uvicorn", "uvicorn"),
    ("jsonschema", "jsonschema"),
    ("mcp", "mcp"),
)


def _probe(method: str, url: str, timeout: float, **kwargs: Any) -> tuple[int | None, str]:
    """Send one request; return (status, problem). status None means not reachable."""
    import httpx

    try:
        response = httpx.request(method, url, timeout=timeout, **kwargs)
    except httpx.HTTPError as exc:
        return None, f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
    return response.status_code, ""


def _doctor_contract(report: DoctorReport, path: str) -> Any:
    from .contract import Contract, ContractError, lint_file

    name = f"contract {path}"
    if not Path(path).is_file():
        report.add(name, False, "file not found", "check the path; contracts are .yaml, .yml or .json files")
        return None
    problems = lint_file(path)
    try:
        contract = Contract.load(path)
    except (ContractError, UnicodeDecodeError) as exc:
        report.add(
            name,
            False,
            f"cannot be loaded: {problems[0] if problems else exc}",
            "run `contractsentinel lint` for every problem; `contractsentinel schema` gives editor validation",
        )
        return None
    who = f"{contract.consumer} → {contract.provider}, {_plural(len(contract.interactions), 'interaction')}"
    report.add(
        name,
        not problems,
        f"{who}, lint clean" if not problems else f"{who}, {_plural(len(problems), 'problem')}; first: {problems[0]}",
        "run `contractsentinel lint` to see every problem",
    )
    return contract


def _doctor_broker(report: DoctorReport, target: str, token: str | None, timeout: float) -> None:
    name = f"broker {target}"
    if target.startswith(("http://", "https://")):
        status, problem = _probe("GET", target.rstrip("/") + "/health", timeout)
        if status is None:
            report.add(
                name, False, f"not reachable: {problem}", "start it with `contractsentinel broker serve`, or check the URL"
            )
            return
        if status != 200:
            report.add(name, False, f"GET /health answered HTTP {status}", "is this a ContractSentinel broker URL?")
            return
    elif not Path(target).exists():
        report.add(name, True, "no database yet; it is created on the first publish")
        return
    try:
        broker = _open_broker(target, token)
        pacticipants = broker.pacticipants()
    except Exception as exc:
        text = str(exc)
        hint = (
            "pass --token or set CONTRACTSENTINEL_BROKER_TOKEN"
            if "401" in text or "403" in text
            else ("check the path is writable, or the URL and token")
        )
        report.add(name, False, f"cannot be used: {type(exc).__name__}: {text}", hint)
        return
    report.add(name, True, f"reachable, {_plural(len(pacticipants), 'pacticipant')} known")


def _doctor_provider(report: DoctorReport, base_url: str, timeout: float) -> None:
    status, problem = _probe("GET", base_url, timeout)
    if status is None:
        report.add(
            f"provider {base_url}",
            False,
            f"not reachable: {problem}",
            "start the provider, and check the scheme, host and port in --base-url",
        )
    else:
        report.add(f"provider {base_url}", True, f"reachable (GET / answered HTTP {status})")


def _doctor_state_hook(report: DoctorReport, state_url: str, timeout: float) -> None:
    probe = {"action": "teardown", "state": "contractsentinel doctor probe", "params": {}, "consumer": "", "provider": ""}
    status, problem = _probe("POST", state_url, timeout, json=probe)
    name = f"state hook {state_url}"
    if status is None:
        report.add(name, False, f"not reachable: {problem}", "start the provider and check --state-url")
    elif status in (404, 405):
        report.add(
            name,
            False,
            f"answered HTTP {status}: no state hook at this URL",
            "expose POST <state-url> that accepts {action, state, params} (see docs/contract-format.md)",
        )
    elif status >= 500:
        report.add(name, False, f"answered HTTP {status} to a teardown probe", "check the provider logs")
    else:
        report.add(name, True, f"answered HTTP {status} to a teardown probe")


def cmd_doctor(args: argparse.Namespace) -> int:
    report = DoctorReport()
    version = sys.version_info
    report.add(
        "python",
        version >= (3, 10),
        f"{platform.python_version()} ({sys.executable})",
        "ContractSentinel needs Python 3.10 or newer, or use the Docker image",
    )
    missing = []
    for module, package in _DEPENDENCIES:
        try:
            __import__(module)
        except ImportError:
            missing.append(package)
    report.add(
        "dependencies",
        not missing,
        f"contractsentinel {__version__}; all runtime dependencies import"
        if not missing
        else f"missing: {', '.join(missing)}",
        "pip install --upgrade contract-sentinel",
    )
    contract = _doctor_contract(report, args.contract) if args.contract else None
    if args.openapi:
        try:
            _load_spec(args.openapi)
            report.add(f"openapi {args.openapi}", True, "loads as OpenAPI 3")
        except CLIError as exc:
            report.add(f"openapi {args.openapi}", False, str(exc), "use an OpenAPI 3.x document (YAML or JSON)")
    if args.broker:
        _doctor_broker(report, args.broker, args.token, args.timeout)
    if args.base_url:
        _doctor_provider(report, args.base_url, args.timeout)
    if args.state_url:
        _doctor_state_hook(report, args.state_url, args.timeout)
    if contract is not None and args.base_url:
        from .verifier import ProviderVerifier

        verifier = ProviderVerifier(args.base_url, state_url=args.state_url, message_url=args.message_url)
        problems = verifier.preflight(contract)
        report.add(
            "verification preflight",
            not problems,
            "every provider state and message has a source" if not problems else "; ".join(problems),
            "pass --state-url for provider states and --message-url for messages (hooks work in any language)",
        )
    _emit([report], args.format)
    return EXIT_OK if report.ok else EXIT_FAILED


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def _add_format(parser: argparse.ArgumentParser, *, junit: bool = False, formats: Sequence[str] = FORMATS) -> None:
    parser.add_argument("--format", choices=formats, default="text", help="output format (default: text)")
    if junit:
        parser.add_argument("--junit", metavar="FILE", help="also write a JUnit XML report for CI")


def _add_broker(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--broker",
        metavar="TARGET",
        help="broker URL (http://...) or SQLite file; default: $CONTRACTSENTINEL_BROKER or .contractsentinel/broker.db",
    )
    parser.add_argument("--token", help="broker bearer token; default: $CONTRACTSENTINEL_BROKER_TOKEN")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="contractsentinel",
        description="Contract testing for HTTP APIs and messages, in any language.",
        epilog="Exit codes: 0 success, 1 a check failed, 2 usage or input error.",
    )
    parser.add_argument("--version", action="version", version=f"contractsentinel {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name: str, handler: Callable[[argparse.Namespace], int], help_text: str, parent: Any = sub) -> Any:
        p = parent.add_parser(name, help=help_text, description=help_text)
        p.set_defaults(handler=handler)
        return p

    def group(name: str, help_text: str) -> Any:
        p = sub.add_parser(name, help=help_text, description=help_text)
        return p.add_subparsers(dest="subcommand", required=True, metavar="SUBCOMMAND")

    p = command("lint", cmd_lint, "check contract files for problems")
    p.add_argument("contracts", nargs="+", metavar="CONTRACT", help="contract file or directory")
    _add_format(p, formats=("text", "json"))

    p = command("mock", cmd_mock, "serve a mock provider built from contracts")
    p.add_argument("contracts", nargs="+", metavar="CONTRACT")
    p.add_argument("--port", type=int, default=8080, help="port (default 8080; 0 = any free port)")
    p.add_argument("--host", default="127.0.0.1", help="interface (default 127.0.0.1; use 0.0.0.0 in Docker)")
    p.add_argument("--cors", action="store_true", help="allow browser calls from any origin")
    p.add_argument(
        "--run",
        metavar="CMD",
        help="run CMD (e.g. your test suite) while the mock is up, with $CONTRACTSENTINEL_MOCK_URL set, then stop",
    )

    p = command("verify", cmd_verify, "verify a running provider against contracts")
    p.add_argument("contract", nargs="?", metavar="CONTRACT", help="contract file or directory")
    p.add_argument("--base-url", required=True, help="where the provider is running")
    p.add_argument("--state-url", help="provider-state hook (POST {action, state, params})")
    p.add_argument("--message-url", help="message hook (POST {id, channel, states} → {payload, metadata})")
    p.add_argument("--header", action="append", metavar="'K: V'", help="extra request header, e.g. auth (repeatable)")
    p.add_argument("--strict", action="store_true", help="fail on response fields the contract does not list")
    p.add_argument("--timeout", type=float, default=10.0, help="seconds per request (default 10)")
    p.add_argument("--provider", help="fetch the contracts to verify for this provider from the broker")
    p.add_argument("--consumer-branch", action="append", metavar="B", help="consumer branch to verify (default main)")
    p.add_argument(
        "--allow-pending",
        action="store_true",
        help="with --provider: report failures of contracts this provider has never passed, without failing (exit 0)",
    )
    p.add_argument("--provider-version", metavar="V")
    p.add_argument("--branch", metavar="B", help="provider branch, recorded with --publish")
    p.add_argument("--publish", action="store_true", help="record the results in the broker")
    _add_broker(p)
    _add_format(p, junit=True)

    p = command("record", cmd_record, "record a contract from live traffic (proxy) or a HAR file")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--upstream", metavar="URL", help="run a recording proxy in front of this provider")
    source.add_argument("--har", metavar="FILE", help="build the contract from a HAR file")
    p.add_argument("--consumer", required=True)
    p.add_argument("--provider", required=True)
    p.add_argument("--out", required=True, metavar="FILE")
    p.add_argument("--port", type=int, default=9000, help="proxy port (default 9000; 0 = any free port)")
    p.add_argument("--base-url", help="HAR only: keep requests to this base URL")
    p.add_argument("--run", metavar="CMD", help="proxy only: run CMD with $CONTRACTSENTINEL_PROXY_URL set, then write")

    openapi_sub = group("openapi", "OpenAPI compatibility, drift and generation")
    p = command("check", cmd_openapi_check, "is the contract compatible with the provider's OpenAPI?", openapi_sub)
    p.add_argument("contract", metavar="CONTRACT")
    p.add_argument("spec", metavar="SPEC")
    _add_format(p, junit=True)
    p = command("drift", cmd_openapi_drift, "does the running provider still match its OpenAPI?", openapi_sub)
    p.add_argument("spec", metavar="SPEC")
    p.add_argument("--base-url", required=True)
    p.add_argument("--header", action="append", metavar="'K: V'")
    p.add_argument("--include-unsafe", action="store_true", help="also call POST/PUT/PATCH/DELETE operations")
    p.add_argument("--timeout", type=float, default=10.0)
    _add_format(p, junit=True)
    p = command("generate", cmd_openapi_generate, "generate a starter contract from an OpenAPI document", openapi_sub)
    p.add_argument("spec", metavar="SPEC")
    p.add_argument("--consumer", required=True)
    p.add_argument("--provider", required=True)
    p.add_argument("--operation", action="append", metavar="ID", help="operationId to include (repeatable)")
    p.add_argument("--out", required=True, metavar="FILE")

    p = command("diff", cmd_diff, "breaking changes between two OpenAPI versions, and who they break")
    p.add_argument("old", metavar="OLD_SPEC")
    p.add_argument("new", metavar="NEW_SPEC")
    p.add_argument("--contracts", action="append", metavar="PATH", help="consumer contract file or directory")
    p.add_argument("--provider", help="also load this provider's contracts from the broker")
    p.add_argument(
        "--fail-on-breaking",
        action="store_true",
        help="exit 1 on any breaking change, even one no given contract uses (the default without contracts)",
    )
    _add_broker(p)
    _add_format(p)

    broker_sub = group("broker", "run the contract broker")
    p = command("serve", cmd_broker_serve, "serve the broker over HTTP", broker_sub)
    p.add_argument("--db", default=".contractsentinel/broker.db", help="SQLite file (default .contractsentinel/broker.db)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=9292)
    p.add_argument("--token", help="require this bearer token (default: $CONTRACTSENTINEL_BROKER_TOKEN)")
    p.add_argument(
        "--webhook",
        action="append",
        metavar="URL",
        help="POST JSON here when a contract changes or a verification is recorded (repeatable; also "
        "$CONTRACTSENTINEL_WEBHOOKS, separated by spaces). Signed when $CONTRACTSENTINEL_WEBHOOK_SECRET is set",
    )

    p = command("publish", cmd_publish, "publish a consumer contract version to the broker")
    p.add_argument("contract", metavar="CONTRACT")
    p.add_argument("--version", required=True)
    p.add_argument("--branch")
    _add_broker(p)

    p = command("publish-spec", cmd_publish_spec, "publish a provider's OpenAPI to the broker (bi-directional)")
    p.add_argument("spec", metavar="SPEC")
    p.add_argument("--provider", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--branch")
    _add_broker(p)

    p = command("record-deployment", cmd_record_deployment, "record that a version is deployed to an environment")
    p.add_argument("pacticipant", metavar="PACTICIPANT")
    p.add_argument("version", metavar="VERSION")
    p.add_argument("environment", metavar="ENVIRONMENT")
    _add_broker(p)

    p = command("can-i-deploy", cmd_can_i_deploy, "is it safe to deploy this version to an environment?")
    p.add_argument("pacticipant", metavar="PACTICIPANT")
    p.add_argument("version", metavar="VERSION")
    p.add_argument("--to", required=True, metavar="ENVIRONMENT")
    _add_broker(p)
    _add_format(p)

    pact_sub = group("pact", "import from or export to Pact files")
    p = command("import", cmd_pact_import, "convert a Pact v2/v3 file to a ContractSentinel contract", pact_sub)
    p.add_argument("pact_file", metavar="PACT_FILE")
    p.add_argument("--out", required=True, metavar="FILE")
    p = command(
        "export", cmd_pact_export, "convert a contract to a Pact file (lists what Pact cannot express)", pact_sub
    )
    p.add_argument("contract", metavar="CONTRACT")
    p.add_argument("--out", required=True, metavar="FILE")
    p.add_argument("--pact-version", choices=("2.0.0", "3.0.0"), default="3.0.0")

    p = command("doctor", cmd_doctor, "check your setup and print a checklist with fixes")
    p.add_argument("--contract", metavar="FILE")
    p.add_argument("--openapi", metavar="SPEC")
    p.add_argument("--broker", metavar="TARGET")
    p.add_argument("--token")
    p.add_argument("--base-url")
    p.add_argument("--state-url")
    p.add_argument("--message-url")
    p.add_argument("--timeout", type=float, default=5.0)
    _add_format(p)

    p = command("schema", cmd_schema, "print the JSON Schema of contract files (for editor autocomplete)")
    p.add_argument("--out", metavar="FILE", help="write to FILE instead of stdout")

    command("mcp", cmd_mcp, "run the MCP server on stdio (for AI assistants)")
    return parser


def _safe_console() -> None:
    """Never crash on ✔/✘ in consoles that are not UTF-8."""
    for stream in (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        if encoding != "utf8" and hasattr(stream, "reconfigure"):
            with contextlib.suppress(ValueError, OSError):
                stream.reconfigure(errors="replace")


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI; return the exit code (0 ok, 1 check failed, 2 usage/input error)."""
    _safe_console()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # --help / --version (0) or a usage error (2)
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
    try:
        return int(args.handler(args))
    except CLIError as exc:
        _err(f"error: {exc}")
    except KeyboardInterrupt:
        _err("interrupted")
        return 130
    except Exception as exc:
        if os.environ.get("CONTRACTSENTINEL_DEBUG"):
            raise
        _err(f"error: {type(exc).__name__}: {exc}")
        _err("(set CONTRACTSENTINEL_DEBUG=1 to see the traceback)")
    finally:
        _close_brokers()
    return EXIT_USAGE
