"""Provider-side verification: replay a contract against the running provider.

For every HTTP interaction the verifier sets up the provider states, sends the
request built from the contract's examples, matches the real response against
the contract and tears the states down again. Message interactions are fetched
from an HTTP hook or from Python callables and matched the same way.

State hook protocol (any language)::

    POST {state_url}
    {"action": "setup" | "teardown", "state": "product exists", "params": {"id": 10},
     "consumer": "web-shop", "provider": "product-service"}

Message hook protocol::

    POST {message_url}
    {"id": "...", "description": "...", "channel": "...", "states": [{"state": ..., "params": {...}}]}
    -> 200 {"payload": {...}, "metadata": {...}}

The verifier never raises because of the provider. Unreachable providers,
timeouts, non-JSON bodies and failing hooks all become interaction errors; a
failing teardown becomes a warning on the result.
"""

from __future__ import annotations

import datetime as _dt
import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from . import matchers
from .contract import Contract, Interaction, MessageInteraction, ProviderState
from .http_match import is_json_content_type, match_body, match_response, media_type, normalise_headers, parse_body
from .matchers import MISSING, MatchOptions, Mismatch
from .reports import JUnitCase, junit_xml, status_word

__all__ = ["InteractionResult", "ProviderVerifier", "VerificationReport"]

_SENSITIVE_HEADERS = frozenset(
    {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key", "api-key", "x-auth-token"}
)
_MAX_TEXT = 2000
_RETRYABLE = (httpx.ConnectError, httpx.ConnectTimeout)  # the request never reached the provider


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


NOT_REACHABLE = "provider not reachable"


@dataclass
class InteractionResult:
    """The outcome of verifying one HTTP interaction or message.

    ``error`` means the check could not be completed (setup failed, provider
    unreachable, ...). ``warnings`` never fail the result (retries, teardown problems).
    """

    interaction_id: str
    description: str
    kind: str  # "http" | "message"
    passed: bool
    mismatches: list[Mismatch] = field(default_factory=list)
    error: str | None = None
    duration_ms: float = 0.0
    request: dict[str, Any] = field(default_factory=dict)
    response: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "interaction_id": self.interaction_id,
            "description": self.description,
            "kind": self.kind,
            "passed": self.passed,
            "mismatches": [m.to_dict() for m in self.mismatches],
            "error": self.error,
            "warnings": list(self.warnings),
            "duration_ms": round(self.duration_ms, 2),
            "request": self.request,
            "response": self.response,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> InteractionResult:
        return cls(
            interaction_id=str(data["interaction_id"]),
            description=str(data.get("description", "")),
            kind=str(data.get("kind", "http")),
            passed=bool(data.get("passed")),
            mismatches=[
                Mismatch(
                    path=str(m.get("path", "")),
                    message=str(m.get("message", "")),
                    expected=str(m.get("expected", "")),
                    actual=m.get("actual"),
                    rule=str(m.get("rule", "")),
                )
                for m in data.get("mismatches") or []
            ],
            error=data.get("error"),
            duration_ms=float(data.get("duration_ms") or 0.0),
            request=dict(data.get("request") or {}),
            response=dict(data.get("response") or {}),
            warnings=[str(w) for w in data.get("warnings") or []],
        )

    @property
    def status(self) -> str:
        """``PASS``, ``FAIL`` (mismatches) or ``ERROR`` (could not check)."""
        if self.passed:
            return "PASS"
        return "ERROR" if self.error and not self.mismatches else "FAIL"

    def problem_lines(self) -> list[str]:
        """Human-readable lines: the error, each mismatch (path, expected, actual, rule) and warnings."""
        lines: list[str] = []
        if self.error:
            lines.append(f"error: {self.error}")
        for m, count in collapse_mismatches(self.mismatches):
            if count > 1:
                lines.append(f"{m.path}: {m.message} ({count} array items)")
            else:
                lines.append(f"{m.path}: {m.message}")
            if m.expected:
                lines.append(f"    expected: {m.expected}")
            lines.append(f"    actual:   {_show(m.actual)}" + (" (first occurrence)" if count > 1 else ""))
            if m.rule:
                lines.append(f"    rule:     {m.rule}")
            if m.path == "$.status" and "body" in self.response:
                # an unexpected status usually comes with an explanation from the provider
                lines.append(f"    provider body: {_clip(_show(self.response['body']), 300)}")
        lines.extend(f"warning: {w}" for w in self.warnings)
        return lines


_INDEX = re.compile(r"\[\d+\]")


def collapse_mismatches(mismatches: list[Mismatch]) -> list[tuple[Mismatch, int]]:
    """Group identical problems in array items: ``items[0].price``, ``items[1].price`` -> ``items[*].price``.

    Returns (representative mismatch, occurrences).
    """
    groups: dict[tuple[str, str, str], list[Mismatch]] = {}
    for m in mismatches:
        key = (_INDEX.sub("[*]", m.path), m.message, m.rule)
        groups.setdefault(key, []).append(m)
    collapsed = []
    for (generic, _message, _rule), items in groups.items():
        first = items[0]
        if len(items) > 1:
            first = Mismatch(generic, first.message, first.expected, first.actual, first.rule)
        collapsed.append((first, len(items)))
    return collapsed


def _show(value: Any) -> str:
    if value is MISSING or value == "<missing>":
        return "<missing>"
    if isinstance(value, str):
        return json.dumps(value)
    return json.dumps(value, default=str)


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


@dataclass
class VerificationReport:
    """All results of verifying one contract against one provider.

    ``pending`` is set by the caller when the provider has never verified this contract
    successfully and asked for that not to fail its build. It changes ``ok``, never ``passed``.
    """

    consumer: str
    provider: str
    provider_version: str | None
    content_hash: str
    results: list[InteractionResult]
    started_at: str
    finished_at: str
    pending: bool = False

    @property
    def passed(self) -> bool:
        return all(r.passed for r in self.results)

    @property
    def ok(self) -> bool:
        """Whether the provider's build may go on: it passed, or its failure is excused."""
        return self.passed or self.excused

    @property
    def excused(self) -> bool:
        """A pending contract's failure is excused, unless the provider was not running: then nothing was checked."""
        unreachable = any((r.error or "").startswith(NOT_REACHABLE) for r in self.results)
        return self.pending and not self.passed and not unreachable

    @property
    def outcome(self) -> str:
        """``PASS``, ``FAIL``, or ``PENDING`` for a failure that does not fail the build."""
        return "PENDING" if self.excused else status_word(self.passed)

    @property
    def pending_note(self) -> str:
        """One sentence on what "pending" means for this result; empty when it is not pending."""
        if not self.pending:
            return ""
        if self.passed:
            return "This was a pending contract. Once this result is published, a later failure fails the build."
        if not self.excused:
            return "This contract is pending, but the provider could not be reached, so nothing was checked and the build fails."
        return (
            f"This contract is pending: {self.provider} has never passed it, so this failure does not fail the build. "
            "can-i-deploy still treats it as not verified."
        )

    @property
    def failures(self) -> list[InteractionResult]:
        return [r for r in self.results if not r.passed]

    def summary(self) -> dict[str, int]:
        passed = sum(1 for r in self.results if r.passed)
        return {"total": len(self.results), "passed": passed, "failed": len(self.results) - passed}

    def to_dict(self) -> dict[str, Any]:
        return {
            "consumer": self.consumer,
            "provider": self.provider,
            "provider_version": self.provider_version,
            "content_hash": self.content_hash,
            "passed": self.passed,
            "pending": self.pending,
            "summary": self.summary(),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "results": [r.to_dict() for r in self.results],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> VerificationReport:
        return cls(
            consumer=str(data["consumer"]),
            provider=str(data["provider"]),
            provider_version=data.get("provider_version"),
            content_hash=str(data.get("content_hash", "")),
            results=[InteractionResult.from_dict(r) for r in data.get("results") or []],
            started_at=str(data.get("started_at", "")),
            finished_at=str(data.get("finished_at", "")),
            pending=data.get("pending") is True,
        )

    def to_text(self) -> str:
        s = self.summary()
        version = f" (provider version {self.provider_version})" if self.provider_version else ""
        lines = [f"Verifying {self.consumer} -> {self.provider}{version}"]
        for r in self.results:
            label = r.interaction_id
            if r.description and r.description != r.interaction_id:
                label += f"  {r.description}"
            kind = "" if r.kind == "http" else f" [{r.kind}]"
            lines.append(f"  {r.status:<5} {label}{kind}  ({r.duration_ms:.0f} ms)")
            lines.extend("        " + line for line in r.problem_lines())
        lines.append(f"{s['total']} checked: {s['passed']} passed, {s['failed']} failed")
        lines.append(f"Result: {self.outcome}")
        if self.pending:
            lines.append(self.pending_note)
        return "\n".join(lines)

    def to_markdown(self) -> str:
        s = self.summary()
        icon = {"PASS": "✅", "PENDING": "🟡"}.get(self.outcome, "❌")
        version = f"`{self.provider_version}`" if self.provider_version else "unknown"
        lines = [
            f"## {icon} Contract verification: {self.consumer} → {self.provider}: {self.outcome}",
            "",
            f"Provider version: {version} · contract `{self.content_hash[:12]}` · "
            f"{s['total']} checked, {s['passed']} passed, {s['failed']} failed",
            "",
            *([f"> {self.pending_note}", ""] if self.pending else []),
            "| Result | Interaction | Kind | Time |",
            "|---|---|---|---|",
        ]
        for r in self.results:
            desc = f" {_md(r.description)}" if r.description and r.description != r.interaction_id else ""
            lines.append(f"| {r.status} | `{r.interaction_id}`{desc} | {r.kind} | {r.duration_ms:.0f} ms |")
        for r in self.results:
            if r.passed and not r.warnings:
                continue
            lines += ["", f"### {r.status}: `{r.interaction_id}`", ""]
            if r.error:
                lines += [f"**Error:** {_md(r.error)}", ""]
            if r.mismatches:
                lines += ["| Path | Problem | Expected | Actual | Rule |", "|---|---|---|---|---|"]
                for m in r.mismatches:
                    lines.append(
                        f"| `{_md(m.path)}` | {_md(m.message)} | {_md(m.expected)} | `{_md(_show(m.actual))}` | {_md(m.rule)} |"
                    )
                lines.append("")
            lines.extend(f"> warning: {_md(w)}" for w in r.warnings)
        return "\n".join(lines).rstrip() + "\n"

    def to_junit_xml(self) -> str:
        classname = f"{self.consumer}.{self.provider}"
        cases = []
        for r in self.results:
            failure = None
            if not r.passed:
                failure = r.error or (str(r.mismatches[0]) if r.mismatches else "failed")
            details = "\n".join(r.problem_lines())
            case = JUnitCase(name=r.interaction_id, classname=classname, time_s=r.duration_ms / 1000.0)
            if failure is not None and self.excused:  # CI fails on <failure>, so a pending one is <skipped>
                case.skipped, case.skipped_text = f"pending contract, not failing the build: {failure}", details
            else:
                case.failure_message, case.failure_text = failure, details
            cases.append(case)
        return junit_xml(f"contract {self.consumer} -> {self.provider}", cases)


def _md(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


# ---------------------------------------------------------------------------
# The verifier
# ---------------------------------------------------------------------------


class _StepError(Exception):
    """A setup or transport problem that becomes an interaction error."""


def _check_url(name: str, url: str | None) -> None:
    if url is None:
        return
    parts = urlsplit(str(url))
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"{name} must be an absolute http:// or https:// URL such as http://localhost:8000, got {url!r}")


class ProviderVerifier:
    """Verify a running provider against contracts.

    State setup is done by ``state_handlers[name](params)`` when there is a
    handler for the state, otherwise by the HTTP ``state_url`` hook.
    ``teardown()`` runs after every interaction. Messages come from
    ``message_handlers[id]()`` (returning ``payload`` or ``(payload, metadata)``)
    or from the ``message_url`` hook. ``retries`` re-sends a request only when
    the connection could not be made (never after a response arrived).
    Raises ``ValueError`` straight away for a URL that is not http(s).
    """

    def __init__(
        self,
        base_url: str,
        *,
        state_url: str | None = None,
        state_handlers: Mapping[str, Callable[[dict], object]] | None = None,
        teardown: Callable[[], object] | None = None,
        message_handlers: Mapping[str, Callable[[], Any]] | None = None,
        message_url: str | None = None,
        strict: bool = False,
        timeout: float = 10.0,
        extra_headers: Mapping[str, str] | None = None,
        provider_version: str | None = None,
        retries: int = 0,
        retry_delay: float = 0.25,
    ) -> None:
        _check_url("base_url", base_url)
        _check_url("state_url", state_url)
        _check_url("message_url", message_url)
        if timeout <= 0:
            raise ValueError(f"timeout must be a positive number of seconds, got {timeout!r}")
        if retries < 0:
            raise ValueError(f"retries must be 0 or more, got {retries!r}")
        self.base_url = base_url.rstrip("/")
        self.state_url = state_url
        self.state_handlers = dict(state_handlers or {})
        self.teardown = teardown
        self.message_handlers = dict(message_handlers or {})
        self.message_url = message_url
        self.strict = strict
        self.timeout = timeout
        self.extra_headers = dict(extra_headers or {})
        self.provider_version = provider_version
        self.retries = int(retries)
        self.retry_delay = max(0.0, float(retry_delay))

    # -- preflight ---------------------------------------------------------

    def preflight(self, contract: Contract, *, check_hooks: bool = True) -> list[str]:
        """Every configuration problem that would make verification fail, found before anything runs.

        Reports missing state handlers, a missing state configuration, messages
        with no source and (with ``check_hooks``) state/message hooks that cannot be reached.
        """
        problems: list[str] = []
        needs: dict[str, list[str]] = {}
        for interaction in contract.interactions:
            for state in interaction.given:
                needs.setdefault(state.name, []).append(interaction.id)
        hook_messages = [m for m in contract.messages if m.id not in self.message_handlers and self.message_url]
        for message in contract.messages:
            if message in hook_messages:
                continue  # the message hook receives the states itself
            for state in message.given:
                needs.setdefault(state.name, []).append(message.id)
        if needs and not self.state_url and not self.state_handlers:
            problems.append(
                f"the contract uses {len(needs)} provider state(s) but neither state_url nor state_handlers is configured"
            )
        if not self.state_url:
            for name, users in needs.items():
                if name not in self.state_handlers:
                    problems.append(
                        f"no handler for provider state {name!r} (used by {', '.join(users)}): "
                        f"add state_handlers[{name!r}] or set state_url"
                    )
        for message in contract.messages:
            if message.id not in self.message_handlers and not self.message_url:
                problems.append(
                    f"no source for message {message.id!r}: add message_handlers[{message.id!r}] or set message_url"
                )
        if check_hooks:
            if self.state_url and any(name not in self.state_handlers for name in needs):
                problems += self._probe("state hook", self.state_url)
            if self.message_url and hook_messages:
                problems += self._probe("message hook", self.message_url)
        return problems

    def _probe(self, what: str, url: str) -> list[str]:
        """Any HTTP answer (even 404/405) proves the hook is reachable; only connection failures count."""
        try:
            with httpx.Client(timeout=min(self.timeout, 5.0)) as client:
                client.request("OPTIONS", url)
        except httpx.TimeoutException:
            return [f"{what} {url} did not answer within {min(self.timeout, 5.0)}s"]
        except httpx.HTTPError as exc:
            return [f"{what} not reachable at {url} ({type(exc).__name__}: {exc}); is the provider running?"]
        return []

    # -- verify ------------------------------------------------------------

    def verify(self, contract: Contract) -> VerificationReport:
        """Verify every interaction and message of ``contract``. Never raises because of the provider."""
        started = _now()
        results: list[InteractionResult] = []
        with httpx.Client(timeout=self.timeout, follow_redirects=False) as client:
            for interaction in contract.interactions:
                results.append(self._run(client, contract, interaction, "http"))
            for message in contract.messages:
                results.append(self._run(client, contract, message, "message"))
        return VerificationReport(
            consumer=contract.consumer,
            provider=contract.provider,
            provider_version=self.provider_version,
            content_hash=contract.content_hash(),
            results=results,
            started_at=started,
            finished_at=_now(),
        )

    def _run(
        self, client: httpx.Client, contract: Contract, item: Interaction | MessageInteraction, kind: str
    ) -> InteractionResult:
        """Verify one item; any problem becomes an error or a warning on its result."""
        start = time.perf_counter()
        result = InteractionResult(item.id, item.description, kind, passed=False)
        done: list[ProviderState] = []
        try:
            if isinstance(item, Interaction):
                self._verify_interaction(client, contract, item, result, done)
            else:
                self._verify_message(client, contract, item, result, done)
        except _StepError as exc:
            result.error = str(exc)
        except Exception as exc:  # a safety net: a bad contract or handler must not stop the whole run
            result.error = f"unexpected error while verifying {item.id!r}: {type(exc).__name__}: {exc}"
        result.warnings += self._teardown_states(client, contract, done, result)
        result.passed = not result.error and not result.mismatches
        result.duration_ms = (time.perf_counter() - start) * 1000.0
        return result

    # -- transport ---------------------------------------------------------

    def _send(self, client: httpx.Client, result: InteractionResult, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """Send with retries on connection failures only. Adds a warning when a retry was needed."""
        attempt = 0
        while True:
            try:
                response = client.request(method, url, **kwargs)
            except _RETRYABLE as exc:
                if attempt >= self.retries:
                    exc.contractsentinel_attempts = attempt + 1  # type: ignore[attr-defined]
                    raise
                attempt += 1
                time.sleep(self.retry_delay * attempt)
                continue
            if attempt:
                result.warnings.append(
                    f"connection to {url} failed at first; it succeeded after {attempt} retr{'y' if attempt == 1 else 'ies'}"
                )
            return response

    @staticmethod
    def _attempts(exc: BaseException) -> str:
        attempts = getattr(exc, "contractsentinel_attempts", 1)
        return f", gave up after {attempts} attempts" if attempts > 1 else ""

    # -- states ------------------------------------------------------------

    def _setup_states(
        self,
        client: httpx.Client,
        contract: Contract,
        states: list[ProviderState],
        done: list[ProviderState],
        result: InteractionResult,
    ) -> None:
        """Set up each state in order, appending to ``done``. Raises _StepError at the first failure."""
        for state in states:
            handler = self.state_handlers.get(state.name)
            if handler is not None:
                try:
                    handler(dict(state.params))
                except Exception as exc:  # user code may raise anything
                    raise _StepError(
                        f"provider state setup failed for {state.name!r}: handler raised {type(exc).__name__}: {exc}"
                    ) from exc
            elif self.state_url:
                self._state_hook(client, contract, state, "setup", result)
            else:
                raise _StepError(f"no handler for provider state {state.name!r} (add state_handlers or state_url)")
            done.append(state)

    def _state_hook(
        self, client: httpx.Client, contract: Contract, state: ProviderState, action: str, result: InteractionResult
    ) -> None:
        url = str(self.state_url)
        payload = {
            "action": action,
            "state": state.name,
            "params": state.params,
            "consumer": contract.consumer,
            "provider": contract.provider,
        }
        prefix = f"provider state {action} failed for {state.name!r}"
        try:
            response = self._send(client, result, "POST", url, json=payload)
        except httpx.TimeoutException as exc:
            raise _StepError(f"{prefix}: state hook {url} did not respond within {self.timeout}s{self._attempts(exc)}") from exc
        except httpx.HTTPError as exc:
            raise _StepError(
                f"{prefix}: state hook not reachable at {url} ({type(exc).__name__}: {exc}{self._attempts(exc)})"
            ) from exc
        if not 200 <= response.status_code < 300:
            raise _StepError(f"{prefix}: state hook returned HTTP {response.status_code}{_body_preview(response)}")

    def _teardown_states(
        self, client: httpx.Client, contract: Contract, done: list[ProviderState], result: InteractionResult
    ) -> list[str]:
        """Tear down hook states in reverse order, then call ``teardown()``. Returns warnings, never raises."""
        warnings: list[str] = []
        for state in reversed(done):
            if state.name in self.state_handlers or not self.state_url:
                continue  # Python handlers clean up through the teardown() callable
            try:
                self._state_hook(client, contract, state, "teardown", result)
            except _StepError as exc:
                warnings.append(str(exc))
        if self.teardown is not None:
            try:
                self.teardown()
            except Exception as exc:  # user code may raise anything
                warnings.append(f"teardown() raised {type(exc).__name__}: {exc}")
        return warnings

    # -- HTTP interactions -------------------------------------------------

    def _verify_interaction(
        self,
        client: httpx.Client,
        contract: Contract,
        interaction: Interaction,
        result: InteractionResult,
        done: list[ProviderState],
    ) -> None:
        self._setup_states(client, contract, interaction.given, done, result)
        method, url, params, headers, content = self._build_request(interaction)
        result.request = {"method": method, "url": url, "query": _query_dict(params), "headers": _redact(headers)}
        if content is not None:
            body = interaction.request.example_body()
            result.request["body"] = _clip(body) if isinstance(body, str) else body
        try:
            response = self._send(client, result, method, url, params=params, headers=headers, content=content)
        except httpx.ConnectTimeout as exc:
            raise _StepError(
                f"{NOT_REACHABLE} at {self.base_url} (connection timed out after {self.timeout}s"
                f"{self._attempts(exc)})"
            ) from exc
        except httpx.TimeoutException as exc:
            raise _StepError(f"provider did not respond within {self.timeout}s ({method} {url})") from exc
        except httpx.ConnectError as exc:
            raise _StepError(
                f"{NOT_REACHABLE} at {self.base_url} ({str(exc) or type(exc).__name__}{self._attempts(exc)})"
            ) from exc
        except httpx.HTTPError as exc:
            raise _StepError(f"request {method} {url} failed: {type(exc).__name__}: {exc}") from exc
        response_headers = normalise_headers(response.headers)
        body = parse_body(response.content, response_headers.get("content-type"))
        result.response = {"status": response.status_code, "headers": _redact(response_headers)}
        if body is not MISSING:
            result.response["body"] = _clip(body) if isinstance(body, str) else body
        strict = self.strict if interaction.strict is None else interaction.strict
        mismatches = match_response(
            interaction.response,
            status=response.status_code,
            headers=response_headers,
            body=body,
            strict=strict,
        )
        if any(m.path == "$.status" for m in mismatches):
            # A different status code means a different response shape: listing every
            # body field as "missing" would bury the real problem.
            mismatches = [m for m in mismatches if not m.path.startswith("$.body")]
        result.mismatches = mismatches

    def _build_request(
        self, interaction: Interaction
    ) -> tuple[str, str, list[tuple[str, str]], dict[str, str], bytes | None]:
        req = interaction.request
        path = req.example_path
        if not path.startswith("/"):
            path = "/" + path
        url = self.base_url + path

        params: list[tuple[str, str]] = []
        for name, spec in req.query.items():
            if matchers.is_optional(spec) and "$example" not in spec:
                continue  # optional and nothing to send
            value = matchers.example_of(spec)
            values = value if isinstance(value, list) else [value]
            params.extend((name, _text(v)) for v in values if v is not None and v is not MISSING)

        headers: dict[str, str] = {}
        for name, spec in req.headers.items():
            if matchers.is_optional(spec) and "$example" not in spec:
                continue
            headers[name] = _text(matchers.example_of(spec))
        lowered = {k.lower(): k for k in headers}
        for name, value in self.extra_headers.items():
            if name.lower() in lowered:
                del headers[lowered[name.lower()]]
            headers[name] = value

        content: bytes | None = None
        body = req.example_body()
        if body is not MISSING:
            content_type = next((v for k, v in headers.items() if k.lower() == "content-type"), None)
            if content_type is None:
                headers["Content-Type"] = "application/json"
                content = json.dumps(body).encode()
            elif media_type(content_type) == "application/x-www-form-urlencoded" and isinstance(body, dict):
                content = urlencode({k: _text(v) for k, v in body.items()}).encode()
            elif isinstance(body, str) and not is_json_content_type(content_type):
                content = body.encode()
            else:
                content = json.dumps(body).encode()
        return req.method.upper(), url, params, headers, content

    # -- messages ----------------------------------------------------------

    def _verify_message(
        self,
        client: httpx.Client,
        contract: Contract,
        message: MessageInteraction,
        result: InteractionResult,
        done: list[ProviderState],
    ) -> None:
        handler = self.message_handlers.get(message.id)
        if handler is not None:
            result.request = {"source": "handler", "message_id": message.id}
            self._setup_states(client, contract, message.given, done, result)
            try:
                produced = handler()
            except Exception as exc:  # user code may raise anything
                raise _StepError(f"message handler for {message.id!r} raised {type(exc).__name__}: {exc}") from exc
            payload, metadata = produced if isinstance(produced, tuple) and len(produced) == 2 else (produced, {})
        elif self.message_url:
            result.request = {"source": "hook", "url": self.message_url, "message_id": message.id}
            payload, metadata = self._fetch_message(client, message, result)
        else:
            raise _StepError(f"no source for message {message.id!r}: add message_handlers[{message.id!r}] or set message_url")
        metadata = metadata if metadata is not None else {}
        result.response = {"payload": payload, "metadata": metadata}
        result.mismatches = match_body(message.payload, payload, path="$.payload", options=MatchOptions(strict=self.strict))
        if message.metadata:
            result.mismatches += matchers.match(message.metadata, metadata, "$.metadata")

    def _fetch_message(
        self, client: httpx.Client, message: MessageInteraction, result: InteractionResult
    ) -> tuple[Any, Any]:
        """Ask the message hook for the message. Returns (payload, metadata); raises _StepError."""
        url = str(self.message_url)
        body = {
            "id": message.id,
            "description": message.description,
            "channel": message.channel,
            "states": [{"state": s.name, "params": s.params} for s in message.given],
        }
        try:
            response = self._send(client, result, "POST", url, json=body)
        except httpx.TimeoutException as exc:
            raise _StepError(
                f"message hook {url} did not respond within {self.timeout}s (message {message.id!r}){self._attempts(exc)}"
            ) from exc
        except httpx.HTTPError as exc:
            raise _StepError(
                f"message hook not reachable at {url} ({type(exc).__name__}: {exc}{self._attempts(exc)})"
            ) from exc
        if response.status_code != 200:
            raise _StepError(
                f"message hook returned HTTP {response.status_code} for message {message.id!r}{_body_preview(response)}"
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise _StepError(f"message hook did not return JSON for message {message.id!r}{_body_preview(response)}") from exc
        if not isinstance(data, dict) or "payload" not in data:
            raise _StepError(
                f"message hook response for {message.id!r} must be a JSON object with a 'payload' key "
                f"(got {_clip(json.dumps(data, default=str), 200)})"
            )
        return data["payload"], data.get("metadata") or {}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _text(value: Any) -> str:
    """A contract example as header/query/form text."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


def _query_dict(params: list[tuple[str, str]]) -> dict[str, Any]:
    """Query pairs for the report: one value as a string, a repeated parameter as a list."""
    grouped: dict[str, list[str]] = {}
    for name, value in params:
        grouped.setdefault(name, []).append(value)
    return {k: v[0] if len(v) == 1 else v for k, v in grouped.items()}


def _redact(headers: Mapping[str, str]) -> dict[str, str]:
    return {k: ("***" if k.lower() in _SENSITIVE_HEADERS else v) for k, v in headers.items()}


def _clip(text: str, limit: int = _MAX_TEXT) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _body_preview(response: httpx.Response) -> str:
    text = response.text.strip()
    return f": {_clip(text, 200)}" if text else ""
