"""The ContractSentinel demo: the whole contract-testing story in one command.

    python examples/demo/run_demo.py

The web-shop (consumer) and product-service (provider) go through ten steps,
from writing the contract to catching a breaking change before it ships. Each
step asserts the outcome it expects and prints what happened. The exit code is 0
only if every expected outcome happened.

Everything runs locally: the providers and the mock listen on 127.0.0.1 and the
broker is a temporary SQLite file.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEMO_DIR = Path(__file__).resolve().parent
REPO_ROOT = DEMO_DIR.parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from contractsentinel.contract import Contract  # noqa: E402

CONTRACT_PATH = DEMO_DIR / "contracts" / "web-shop--product-service.yaml"
SPEC_V1 = DEMO_DIR / "openapi" / "product-service.v1.yaml"
SPEC_V2 = DEMO_DIR / "openapi" / "product-service.v2.yaml"
CONSUMER_TESTS = DEMO_DIR / "web_shop" / "test_client_contract.py"

CONSUMER, PROVIDER = "web-shop", "product-service"
OK, FAIL = "✔", "✘"
INDENT = "       "


@dataclass
class Outcome:
    """What one step found: did the expected outcome happen, and the evidence."""

    ok: bool
    summary: str
    details: list[str] = field(default_factory=list)


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _row_text(row: Any) -> str:
    mark = OK if _attr(row, "ok") else FAIL
    return (
        f"{mark} {_attr(row, 'consumer')} {_attr(row, 'consumer_version')} → "
        f"{_attr(row, 'provider')} {_attr(row, 'provider_version')}: {_attr(row, 'reason')}"
    )


def _matcher_keys(spec: Any, found: set[str]) -> set[str]:
    if isinstance(spec, dict):
        for key, value in spec.items():
            if isinstance(key, str) and key.startswith("$"):
                found.add(key)
            _matcher_keys(value, found)
    elif isinstance(spec, list):
        for item in spec:
            _matcher_keys(item, found)
    return found


class Demo:
    """Holds the shared pieces of the story: contract, broker and running providers."""

    def __init__(self, stack: ExitStack, workdir: Path) -> None:
        self.stack = stack
        self.workdir = workdir
        self.contract = Contract.load(CONTRACT_PATH)
        self._broker: Any = None
        self._providers: dict[str, str] = {}

    @property
    def broker(self) -> Any:
        if self._broker is None:
            from contractsentinel.broker import BrokerStore

            self._broker = BrokerStore(self.workdir / "broker.db")
            self.stack.callback(self._broker.close)
        return self._broker

    def provider(self, variant: str) -> str:
        """Start product-service ``variant`` on a free port (once) and return its URL."""
        if variant not in self._providers:
            from contractsentinel._server import BackgroundServer
            from examples.demo.product_service import create_app

            server = self.stack.enter_context(BackgroundServer(create_app(variant)))
            self._providers[variant] = server.url
        return self._providers[variant]

    def verifier(self, variant: str, version: str) -> Any:
        from contractsentinel.verifier import ProviderVerifier

        url = self.provider(variant)
        return ProviderVerifier(
            url,
            state_url=f"{url}/_contract/state",
            message_url=f"{url}/_contract/messages",
            provider_version=version,
        )

    # -- the ten steps -------------------------------------------------------

    def step_lint(self) -> Outcome:
        from contractsentinel.contract import lint_file

        problems = lint_file(CONTRACT_PATH)  # YAML syntax, JSON Schema and semantic checks
        used = sorted(_matcher_keys(self.contract.to_dict(), set()) - {"$example", "$description"})
        summary = (
            f"contract is clean: {len(self.contract.interactions)} HTTP interactions, "
            f"{len(self.contract.messages)} message, {len(self.contract.provider_states)} provider states"
        )
        if problems:
            return Outcome(False, f"{len(problems)} lint problem(s)", problems)
        return Outcome(True, summary, [f"matchers used: {' '.join(used)}"])

    def step_consumer_tests(self) -> Outcome:
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            [str(REPO_ROOT / "src"), str(REPO_ROOT), *filter(None, [env.get("PYTHONPATH")])]
        )
        command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", str(CONSUMER_TESTS)]
        proc = subprocess.run(command, cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=180)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        last = lines[-1] if lines else proc.stderr.strip()[-200:]
        shown = f"$ python -m pytest {CONSUMER_TESTS.relative_to(REPO_ROOT).as_posix()}"
        if proc.returncode != 0:
            tail = (lines or proc.stderr.splitlines())[-15:]
            if "No module named pytest" in proc.stderr:
                tail.append('pytest is needed for this step: pip install -e ".[dev]"')
            return Outcome(False, f"consumer tests failed: {last}", [shown, *tail])
        return Outcome(
            True,
            f"consumer tests pass against the mock ({last.strip('= ')})",
            [shown, "assert_all_used(): every interaction in the contract was exercised by the client"],
        )

    def step_publish(self) -> Outcome:
        result = self.broker.publish_contract(self.contract, "1.0.0", branch="main")
        expected_hash = self.contract.content_hash()
        ok = _attr(result, "content_hash") == expected_hash
        return Outcome(
            ok,
            f"published {CONSUMER} 1.0.0 (branch main) to the broker",
            [f"content hash {expected_hash[:12]}…  broker: {self.workdir / 'broker.db'}"],
        )

    def step_verify_v1(self) -> Outcome:
        verifier = self.verifier("v1", "1.0.0")
        preflight = verifier.preflight(self.contract)
        report = verifier.verify(self.contract)
        self.broker.record_verification(
            provider=PROVIDER,
            provider_version="1.0.0",
            consumer=CONSUMER,
            content_hash=self.contract.content_hash(),
            success=report.passed,
            results=report.to_dict(),
            branch="main",
        )
        summary = report.summary()
        details = [f"preflight: {'; '.join(preflight) if preflight else 'every provider state has a handler'}"]
        details += [_result_line(r) for r in report.results]
        details.append(
            f"recorded: {PROVIDER} 1.0.0 verified {CONSUMER}'s contract → {'success' if report.passed else 'failure'}"
        )
        if not report.passed:
            details += _mismatch_lines(report)
        ok = report.passed and not preflight
        return Outcome(
            ok,
            f"PASS: {summary['passed']}/{summary['total']} interactions verified against {PROVIDER} v1 "
            f"(with state and message hooks)",
            details,
        )

    def step_can_i_deploy_consumer(self) -> Outcome:
        self.broker.record_deployment(PROVIDER, "1.0.0", "production")
        decision = self.broker.can_i_deploy(CONSUMER, "1.0.0", "production")
        details = [f"recorded deployment: {PROVIDER} 1.0.0 → production"]
        details += [_row_text(row) for row in _attr(decision, "rows", [])]
        if decision.ok:
            self.broker.record_deployment(CONSUMER, "1.0.0", "production")
            details.append(f"recorded deployment: {CONSUMER} 1.0.0 → production")
        return Outcome(
            bool(decision.ok),
            f"can-i-deploy {CONSUMER} 1.0.0 --to production → {'YES' if decision.ok else 'NO'}",
            details,
        )

    def step_openapi_v1(self) -> Outcome:
        from contractsentinel.openapi import check_compatibility, drift_check, load_spec

        spec = load_spec(SPEC_V1)
        compat = check_compatibility(self.contract, spec)
        drift = drift_check(spec, self.provider("v1"))
        errors = [f for f in compat.findings if f.severity == "error"]
        details = [
            f"{OK if compat.compatible else FAIL} compatibility: {compat.checked} interactions checked against "
            f"{SPEC_V1.name}, {len(errors)} error(s), {len(compat.findings) - len(errors)} warning(s)",
            f"{OK if drift.ok else FAIL} drift: {drift.checked} operation(s) called on live v1, "
            f"{len(drift.findings)} finding(s)",
        ]
        details += [
            f"  {f.severity}: {f.interaction_id} {f.location} {f.path}: {f.message}" for f in compat.findings[:6]
        ]
        details += [f"  {f.severity}: {f.method} {f.path}: {f.message}" for f in drift.findings[:6]]
        return Outcome(
            compat.compatible and drift.ok,
            "the contract is compatible with the v1 OpenAPI, and the v1 OpenAPI matches the running v1",
            details,
        )

    def step_verify_v2(self) -> Outcome:
        report = self.verifier("v2", "2.0.0").verify(self.contract)
        paths = [m.path for r in report.results for m in r.mismatches]
        self.broker.record_verification(
            provider=PROVIDER,
            provider_version="2.0.0",
            consumer=CONSUMER,
            content_hash=self.contract.content_hash(),
            success=report.passed,
            results=report.to_dict(),
            branch="main",
        )
        decision = self.broker.can_i_deploy(PROVIDER, "2.0.0", "production")
        rows = list(_attr(decision, "rows", []))
        names_consumer = any(_attr(r, "consumer") == CONSUMER and not _attr(r, "ok") for r in rows)
        summary = report.summary()
        details = [_result_line(r) for r in report.results]
        details += _mismatch_lines(report)
        details.append(
            f"recorded: {PROVIDER} 2.0.0 verified {CONSUMER}'s contract → {'success' if report.passed else 'failure'}"
        )
        details.append(f"can-i-deploy {PROVIDER} 2.0.0 --to production → {'YES' if decision.ok else 'NO'}")
        details += [f"  {_row_text(row)}" for row in rows]
        checks = {
            "verification failed": not report.passed,
            "a mismatch names $.body.price": "$.body.price" in paths,
            "can-i-deploy says NO": not decision.ok,
            f"the NO names {CONSUMER}": names_consumer,
        }
        missing = [name for name, passed in checks.items() if not passed]
        if missing:
            details.append(f"expected but did not happen: {', '.join(missing)}")
        return Outcome(
            not missing,
            f"FAIL as expected: {summary['failed']}/{summary['total']} interactions broken by v2, "
            f"and can-i-deploy blocks the release",
            details,
        )

    def step_drift_v2(self) -> Outcome:
        from contractsentinel.openapi import drift_check, load_spec

        drift = drift_check(load_spec(SPEC_V1), self.provider("v2"))
        details = []
        for finding in drift.findings[:5]:
            details.append(f"{finding.method} {finding.path} → {finding.status}: {finding.message}")
            details += [f"  {line}" for line in list(finding.details)[:2]]
        return Outcome(
            not drift.ok,
            f"drift found: the v1 OpenAPI no longer describes the running service ({len(drift.findings)} finding(s))",
            details,
        )

    def step_diff(self) -> Outcome:
        from contractsentinel.diff import analyse
        from contractsentinel.openapi import load_spec

        report = analyse(load_spec(SPEC_V1), load_spec(SPEC_V2), [self.contract])
        affected = {a.get("consumer") for impact in report.blocking for a in impact.affected}
        details = [f"{len(report.breaking)} breaking change(s), {len(report.blocking)} blocking a consumer"]
        for impact in report.blocking[:5]:
            change = impact.change
            hits = ", ".join(sorted({f"{a.get('consumer')}/{a.get('interaction_id')}" for a in impact.affected}))
            details.append(f"{FAIL} {change.message}")
            details.append(f"    breaks {hits}")
        if len(report.blocking) > 5:
            details.append(f"… and {len(report.blocking) - 5} more")
        ok = bool(report.breaking) and bool(report.blocking) and CONSUMER in affected and not report.ok
        return Outcome(
            ok, f"diff v1 → v2: breaking changes that block {', '.join(sorted(affected)) or 'nobody'}", details
        )

    def step_pact_export(self) -> Outcome:
        import json

        from contractsentinel.pact import export_pact

        pact, warnings = export_pact(self.contract)
        out = self.workdir / f"{CONSUMER}-{PROVIDER}.pact.json"
        out.write_text(json.dumps(pact, indent=2), encoding="utf-8")
        details = [f"wrote {out.name} ({len(pact.get('interactions', []))} interactions)"]
        # the optional/nullable warnings first: they are the gap this project exists for
        ranked = sorted(warnings, key=lambda w: not ("optional" in w.lower() or "nullable" in w.lower()))
        details += [f"warning: {w}" for w in ranked[:5]]
        if len(warnings) > 5:
            details.append(f"… and {len(warnings) - 5} more")
        ok = bool(warnings) and any("optional" in w.lower() for w in warnings)
        return Outcome(ok, f"exported to Pact; {len(warnings)} warning(s) list what Pact cannot express", details)


def _result_line(result: Any) -> str:
    mark = OK if result.passed else FAIL
    extra = f"  error: {result.error}" if result.error else ""
    return f"{mark} {result.interaction_id:<28} {result.kind:<8} {result.duration_ms:6.0f} ms{extra}"


def _mismatch_lines(report: Any, limit: int = 6) -> list[str]:
    from contractsentinel.verifier import collapse_mismatches  # items[0].x, items[1].x ... -> items[*].x

    lines = []
    for result in report.results:
        for mismatch, count in collapse_mismatches(result.mismatches):
            suffix = f" ({count} array items)" if count > 1 else ""
            lines.append(f"  {result.interaction_id}: {mismatch}{suffix}")
    if len(lines) > limit:
        lines = [*lines[:limit], f"  … and {len(lines) - limit} more mismatch(es)"]
    return lines


STEPS: list[tuple[str, str]] = [
    ("Lint the consumer contract", "step_lint"),
    ("Consumer tests: web-shop's ProductClient against the ContractSentinel mock", "step_consumer_tests"),
    ("Publish the contract to the broker", "step_publish"),
    ("Provider v1: verify the real service against the contract", "step_verify_v1"),
    ("Deploy and ask can-i-deploy for the consumer", "step_can_i_deploy_consumer"),
    ("OpenAPI: compatibility with the v1 spec, and drift of the v1 spec vs live v1", "step_openapi_v1"),
    ("Provider v2 renames price → unit_price and adds JPY: verify it", "step_verify_v2"),
    ("Drift: the v1 spec against the running v2", "step_drift_v2"),
    ("OpenAPI diff v1 → v2, with consumer impact", "step_diff"),
    ("Export the contract to Pact", "step_pact_export"),
]


def _run(number: int, title: str, func: Callable[[], Outcome], write: Callable[[str], None]) -> Outcome:
    write(f"\n[{number}/{len(STEPS)}] {title}")
    started = time.perf_counter()
    try:
        outcome = func()
    except Exception as exc:  # a crash is a failed expectation, not the end of the story
        tb = traceback.format_exc().strip().splitlines()
        outcome = Outcome(False, f"unexpected error: {type(exc).__name__}: {exc}", tb[-6:])
    elapsed = time.perf_counter() - started
    write(f"{INDENT}{OK if outcome.ok else FAIL} {outcome.summary}  ({elapsed:.1f}s)")
    for line in outcome.details:
        write(f"{INDENT}  {line}")
    return outcome


def main() -> int:
    """Run the ten steps and return 0 only if every expected outcome happened."""
    write = print
    started = time.perf_counter()
    write("ContractSentinel demo: web-shop (consumer) ↔ product-service (provider)")
    write("=" * 72)
    results: list[tuple[int, str, Outcome]] = []
    with ExitStack() as stack:
        workdir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="contractsentinel-demo-")))
        demo = Demo(stack, workdir)
        for number, (title, method) in enumerate(STEPS, start=1):
            results.append((number, title, _run(number, title, getattr(demo, method), write)))
    failed = [number for number, _, outcome in results if not outcome.ok]
    write("\n" + "=" * 72)
    elapsed = time.perf_counter() - started
    if failed:
        write(
            f"{FAIL} {len(failed)} of {len(STEPS)} expected outcomes did NOT happen "
            f"(step {', '.join(map(str, failed))}). Exit code 1.  [{elapsed:.1f}s]"
        )
        return 1
    write(f"{OK} All {len(STEPS)} expected outcomes happened. Exit code 0.  [{elapsed:.1f}s]")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    sys.exit(main())
