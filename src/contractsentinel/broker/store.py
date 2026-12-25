"""The broker's storage and decisions, on one SQLite file (or ``:memory:``).

The same :class:`BrokerStore` is used in-process (no server needed) and behind the REST
API in :mod:`contractsentinel.broker.server`. Versions are immutable: publishing a different
contract or spec under an existing version raises :class:`BrokerConflictError`.
``can_i_deploy`` fails closed: anything uncertain is a NO with the reason.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..contract import Contract, ContractError

__all__ = [
    "BrokerAuthError",
    "BrokerConflictError",
    "BrokerError",
    "BrokerInputError",
    "BrokerStore",
    "ContractToVerify",
    "DeployDecision",
    "MatrixRow",
]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS versions (
    pacticipant TEXT NOT NULL,
    version TEXT NOT NULL,
    branch TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (pacticipant, version)
);
CREATE TABLE IF NOT EXISTS contracts (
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
CREATE INDEX IF NOT EXISTS ix_contracts_provider ON contracts (provider, branch);
-- Further branches a published version was published from (e.g. main, after a fast-forward merge).
-- after_id is the newest contracts.id at that moment, so "latest on the branch" can be ordered.
CREATE TABLE IF NOT EXISTS contract_branches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contract_id INTEGER NOT NULL,
    branch TEXT NOT NULL,
    after_id INTEGER NOT NULL,
    UNIQUE (contract_id, branch)
);
CREATE TABLE IF NOT EXISTS verifications (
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
CREATE INDEX IF NOT EXISTS ix_verifications_key ON verifications (provider, provider_version, consumer, content_hash);
CREATE TABLE IF NOT EXISTS deployments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pacticipant TEXT NOT NULL,
    version TEXT NOT NULL,
    environment TEXT NOT NULL,
    deployed_at TEXT NOT NULL,
    undeployed_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_deployments_env ON deployments (environment, undeployed_at);
CREATE TABLE IF NOT EXISTS specs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    version TEXT NOT NULL,
    branch TEXT,
    content_hash TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (provider, version)
);
"""
SCHEMA_VERSION = "1"


class BrokerError(Exception):
    """A broker operation failed (unreachable server, server error, bad response)."""


class BrokerInputError(BrokerError, ValueError):
    """The request is invalid: a missing or malformed field. Maps to HTTP 400."""


class BrokerConflictError(BrokerError):
    """A different contract or spec is already published under this version. Maps to HTTP 409."""


class BrokerAuthError(BrokerError):
    """The broker rejected the bearer token. Maps to HTTP 401."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _text(name: str, value: Any, *, required: bool = True) -> str | None:
    """Validate a name/version field: a non-empty string without control characters."""
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise BrokerInputError(f"field '{name}' is required")
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise BrokerInputError(f"field '{name}' must be a string, got {type(value).__name__}")
    text = str(value).strip()
    if any(ord(ch) < 32 for ch in text):
        raise BrokerInputError(f"field '{name}' must not contain control characters")
    if len(text) > 255:
        raise BrokerInputError(f"field '{name}' is longer than 255 characters")
    return text


def _short(content_hash: str) -> str:
    return content_hash[:12]


def _failure_reason(results: str | None, limit: int = 300) -> str:
    """One line on why a verification failed, from its stored report. API callers may store any JSON object."""
    try:
        items = json.loads(results or "{}").get("results")
        problems = []
        for item in items if isinstance(items, list) else []:
            if item.get("passed") is not True:
                mismatches = item.get("mismatches") or []
                found = [item["error"]] if item.get("error") else [f"{m['path']}: {m['message']}" for m in mismatches]
                problems += [f"{item['interaction_id']}: {text}" for text in found or ["failed"]]
    except (ValueError, TypeError, KeyError, AttributeError):
        problems = []
    if not problems:
        return "no details were recorded"
    first = problems[0] if len(problems[0]) <= limit else problems[0][: limit - 1] + "…"
    return first + (f" (+{len(problems) - 1} more)" if len(problems) > 1 else "")


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass
class ContractToVerify:
    """A contract the provider should verify, and why (latest on a branch, deployed in an environment)."""

    consumer: str
    version: str
    branch: str | None
    content_hash: str
    contract: Contract
    reasons: list[str] = field(default_factory=list)
    pending: bool = False  # no version of the provider has ever verified this contract successfully

    def to_dict(self) -> dict[str, Any]:
        return {
            "consumer": self.consumer,
            "version": self.version,
            "branch": self.branch,
            "content_hash": self.content_hash,
            "reasons": list(self.reasons),
            "pending": self.pending,
            "contract": self.contract.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ContractToVerify:
        return cls(
            consumer=data["consumer"],
            version=data["version"],
            branch=data.get("branch"),
            content_hash=data["content_hash"],
            contract=Contract.from_dict(data["contract"]),
            reasons=list(data.get("reasons") or []),
            pending=data.get("pending") is True,  # a 0.1 broker does not send it: not pending, so failures count
        )


@dataclass
class MatrixRow:
    """One consumer-version / provider-version pair considered by can-i-deploy."""

    consumer: str
    consumer_version: str
    provider: str
    provider_version: str
    ok: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "consumer": self.consumer,
            "consumer_version": self.consumer_version,
            "provider": self.provider,
            "provider_version": self.provider_version,
            "ok": self.ok,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MatrixRow:
        return cls(
            consumer=data["consumer"],
            consumer_version=data["consumer_version"],
            provider=data["provider"],
            provider_version=data.get("provider_version") or "",
            ok=bool(data["ok"]),
            reason=data.get("reason", ""),
        )


@dataclass
class DeployDecision:
    """The answer to "can I deploy this version to this environment?" with one row per relationship."""

    ok: bool
    pacticipant: str
    version: str
    environment: str
    rows: list[MatrixRow]
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "pacticipant": self.pacticipant,
            "version": self.version,
            "environment": self.environment,
            "reason": self.reason,
            "rows": [r.to_dict() for r in self.rows],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DeployDecision:
        return cls(
            ok=bool(data["ok"]),
            pacticipant=data["pacticipant"],
            version=data["version"],
            environment=data["environment"],
            rows=[MatrixRow.from_dict(r) for r in data.get("rows") or []],
            reason=data.get("reason", ""),
        )

    def _headline(self) -> str:
        verdict = "YES" if self.ok else "NO"
        return f"can-i-deploy {self.pacticipant} {self.version} to {self.environment}: {verdict}"

    def to_text(self) -> str:
        lines = [self._headline()]
        if self.reason:
            lines.append(f"  {self.reason}")
        for row in self.rows:
            provider = f"{row.provider} {row.provider_version}".strip()
            lines.append(
                f"  {'OK  ' if row.ok else 'FAIL'} {row.consumer} {row.consumer_version} -> {provider}: {row.reason}"
            )
        return "\n".join(lines)

    def to_markdown(self) -> str:
        lines = [f"### {self._headline()}", ""]
        if self.reason:
            lines += [self.reason, ""]
        if self.rows:
            lines += ["| | Consumer | Provider | Reason |", "|---|---|---|---|"]
            for row in self.rows:
                provider = f"{row.provider} {row.provider_version}".strip()
                reason = row.reason.replace("|", "\\|")
                lines.append(
                    f"| {'✅' if row.ok else '❌'} | {row.consumer} {row.consumer_version} | {provider} | {reason} |"
                )
        return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------


class BrokerStore:
    """Thread-safe SQLite broker. ``path`` is a file (created with its tables) or ``":memory:"``.

    File databases use WAL mode and a busy timeout, so several processes and threads can
    share one file; every write runs in its own ``BEGIN IMMEDIATE`` transaction.
    """

    def __init__(self, path: str | Path = ":memory:", *, busy_timeout_ms: int = 10_000) -> None:
        self.path = str(path)
        self._lock = threading.RLock()
        try:
            self._conn = sqlite3.connect(
                self.path, check_same_thread=False, isolation_level=None, timeout=busy_timeout_ms / 1000
            )
        except sqlite3.Error as exc:
            raise BrokerError(f"cannot open broker database {self.path}: {exc}") from exc
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
            if self.path != ":memory:" and not self.path.startswith("file::memory:"):
                self._conn.execute("PRAGMA journal_mode = WAL")
                self._conn.execute("PRAGMA synchronous = NORMAL")
            self._init_schema()
        except sqlite3.Error as exc:
            self._conn.close()
            raise BrokerError(f"cannot initialise broker database {self.path}: {exc}") from exc

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))

    # -- plumbing ------------------------------------------------------------

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                yield self._conn
            finally:
                self._conn.execute("COMMIT")

    def close(self) -> None:
        """Close the database connection."""
        with self._lock:
            self._conn.close()

    def __enter__(self) -> BrokerStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"BrokerStore({self.path!r})"

    @staticmethod
    def _register_version(conn: sqlite3.Connection, pacticipant: str, version: str, branch: str | None) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO versions (pacticipant, version, branch, created_at) VALUES (?, ?, ?, ?)",
            (pacticipant, version, branch, _now()),
        )
        if branch:
            conn.execute(
                "UPDATE versions SET branch = ? WHERE pacticipant = ? AND version = ? AND branch IS NULL",
                (branch, pacticipant, version),
            )

    # -- contracts -----------------------------------------------------------

    def publish_contract(self, contract: Contract | dict[str, Any], version: str, branch: str | None = None) -> dict[str, Any]:
        """Publish ``contract`` as consumer ``version``. Re-publishing the same content is a no-op
        (``created: False``), except that a new ``branch`` is added to the version's branches;
        different content under the same version raises :class:`BrokerConflictError`.
        ``content_changed`` says whether this differs from what the consumer last published for the
        provider on that branch (or at all, for the first publication on a branch).
        """
        if isinstance(contract, dict):
            try:
                contract = Contract.from_dict(contract)
            except ContractError as exc:
                raise BrokerInputError(f"field 'contract' is not a valid contract: {exc}") from exc
        if not isinstance(contract, Contract):
            raise BrokerInputError("field 'contract' must be a contract")
        version_text = _text("version", version)
        branch_text = _text("branch", branch, required=False)
        content_hash = contract.content_hash()
        body = json.dumps(contract.to_dict())
        with self._write() as conn:
            existing = conn.execute(
                "SELECT id, content_hash, branch, created_at FROM contracts "
                "WHERE consumer = ? AND provider = ? AND version = ?",
                (contract.consumer, contract.provider, version_text),
            ).fetchone()
            if existing is not None:
                if existing["content_hash"] != content_hash:
                    raise BrokerConflictError(
                        f"{contract.consumer} {version_text} already has a different contract with {contract.provider} "
                        f"(published hash {_short(existing['content_hash'])}, new hash {_short(content_hash)}). "
                        "Versions are immutable: publish the change under a new version."
                    )
                changed = False
                if branch_text and branch_text != existing["branch"]:
                    previous = self._previous_hash(conn, contract, branch_text)
                    linked = conn.execute(
                        "INSERT OR IGNORE INTO contract_branches (contract_id, branch, after_id) "
                        "SELECT ?, ?, MAX(id) FROM contracts",
                        (existing["id"], branch_text),
                    ).rowcount
                    changed = bool(linked) and previous != content_hash
                return {
                    "consumer": contract.consumer,
                    "provider": contract.provider,
                    "version": version_text,
                    "branch": existing["branch"],
                    "content_hash": content_hash,
                    "created": False,
                    "content_changed": changed,
                    "created_at": existing["created_at"],
                }
            created_at = _now()
            changed = self._previous_hash(conn, contract, branch_text) != content_hash
            conn.execute(
                "INSERT INTO contracts (consumer, provider, version, branch, content_hash, body, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (contract.consumer, contract.provider, version_text, branch_text, content_hash, body, created_at),
            )
            self._register_version(conn, contract.consumer, version_text, branch_text)
        return {
            "consumer": contract.consumer,
            "provider": contract.provider,
            "version": version_text,
            "branch": branch_text,
            "content_hash": content_hash,
            "created": True,
            "content_changed": changed,
            "created_at": created_at,
        }

    def _previous_hash(self, conn: sqlite3.Connection, contract: Contract, branch: str | None) -> str | None:
        """The hash this consumer last published for the provider on ``branch``, or else on any branch."""
        latest = self._latest_on_branch(conn, contract.provider, branch).get(contract.consumer) if branch else None
        row = conn.execute(
            "SELECT content_hash FROM contracts WHERE consumer = ? AND provider = ? AND (id = ? OR ? IS NULL) "
            "ORDER BY id DESC LIMIT 1",
            (contract.consumer, contract.provider, latest, latest),
        ).fetchone()
        return row["content_hash"] if row else None

    def get_contract(self, consumer: str, provider: str, version: str) -> Contract | None:
        """The contract ``consumer`` published for ``provider`` at ``version``, or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT body FROM contracts WHERE consumer = ? AND provider = ? AND version = ?",
                (_text("consumer", consumer), _text("provider", provider), _text("version", version)),
            ).fetchone()
        return Contract.from_dict(json.loads(row["body"])) if row else None

    @staticmethod
    def _ever_verified(conn: sqlite3.Connection, provider: str | None, consumer: str, content_hash: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM verifications WHERE provider = ? AND consumer = ? AND content_hash = ? AND success = 1 LIMIT 1",
            (provider, consumer, content_hash),
        ).fetchone() is not None

    @staticmethod
    def _latest_on_branch(conn: sqlite3.Connection, provider: str | None, branch: str) -> dict[str, int]:
        """For each consumer of ``provider``, the id of the contract it published last from ``branch``."""
        rows = conn.execute(
            "SELECT consumer, id, id AS position, 0 AS link FROM contracts WHERE provider = ? AND branch = ? "
            "UNION ALL SELECT c.consumer, c.id, b.after_id, b.id FROM contract_branches b "
            "JOIN contracts c ON c.id = b.contract_id WHERE c.provider = ? AND b.branch = ? "
            "ORDER BY position, link",
            (provider, branch, provider, branch),
        ).fetchall()
        return {row["consumer"]: row["id"] for row in rows}  # the last one wins

    def contracts_for_verification(self, provider: str, branches: tuple[str, ...] | list[str] = ("main",)) -> list[ContractToVerify]:
        """The latest contract of each consumer on each branch, plus contracts of deployed consumer versions.

        Deduplicated by content hash (reasons merged), so unchanged contracts are verified once.
        ``pending`` marks a contract that no version of the provider has ever verified successfully.
        """
        provider_text = _text("provider", provider)
        if isinstance(branches, str):
            branches = (branches,)
        found: dict[str, ContractToVerify] = {}

        def add(row: sqlite3.Row, reason: str) -> None:
            item = found.get(row["content_hash"])
            if item is None:
                found[row["content_hash"]] = ContractToVerify(
                    consumer=row["consumer"],
                    version=row["version"],
                    branch=row["branch"],
                    content_hash=row["content_hash"],
                    contract=Contract.from_dict(json.loads(row["body"])),
                    reasons=[reason],
                )
            elif reason not in item.reasons:
                item.reasons.append(reason)

        with self._read() as conn:
            for branch in branches:
                for _, contract_id in sorted(self._latest_on_branch(conn, provider_text, branch).items()):
                    row = conn.execute("SELECT * FROM contracts WHERE id = ?", (contract_id,)).fetchone()
                    add(row, f"latest from branch {branch}")
            deployed = conn.execute(
                "SELECT c.*, d.environment FROM deployments d JOIN contracts c "
                "ON c.consumer = d.pacticipant AND c.version = d.version AND c.provider = ? "
                "WHERE d.undeployed_at IS NULL ORDER BY d.environment, c.consumer",
                (provider_text,),
            ).fetchall()
            for row in deployed:
                add(row, f"deployed in {row['environment']}")
            for item in found.values():
                item.pending = not self._ever_verified(conn, provider_text, item.consumer, item.content_hash)
        return list(found.values())

    # -- verifications ---------------------------------------------------------

    def record_verification(
        self,
        *,
        provider: str,
        provider_version: str,
        consumer: str,
        content_hash: str,
        success: bool,
        results: dict[str, Any] | None = None,
        branch: str | None = None,
    ) -> dict[str, Any]:
        """Record that ``provider_version`` verified (or failed) the contract with ``content_hash``."""
        provider_text = _text("provider", provider)
        provider_version_text = _text("provider_version", provider_version)
        consumer_text = _text("consumer", consumer)
        hash_text = _text("content_hash", content_hash)
        branch_text = _text("branch", branch, required=False)
        if not isinstance(success, bool):
            raise BrokerInputError("field 'success' must be true or false")
        if results is not None and not isinstance(results, dict):
            raise BrokerInputError("field 'results' must be an object")
        try:
            results_text = json.dumps(results) if results is not None else None
        except (TypeError, ValueError) as exc:
            raise BrokerInputError(f"field 'results' is not JSON-serialisable: {exc}") from exc
        created_at = _now()
        with self._write() as conn:
            known = conn.execute(
                "SELECT 1 FROM contracts WHERE consumer = ? AND provider = ? AND content_hash = ? LIMIT 1",
                (consumer_text, provider_text, hash_text),
            ).fetchone()
            cursor = conn.execute(
                "INSERT INTO verifications (provider, provider_version, consumer, content_hash, success, results, branch, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (provider_text, provider_version_text, consumer_text, hash_text, int(success), results_text, branch_text,
                 created_at),
            )
            self._register_version(conn, provider_text, provider_version_text, branch_text)
        return {
            "id": cursor.lastrowid,
            "provider": provider_text,
            "provider_version": provider_version_text,
            "consumer": consumer_text,
            "content_hash": hash_text,
            "success": success,
            "branch": branch_text,
            "created_at": created_at,
            "contract_known": known is not None,
        }

    # -- deployments -----------------------------------------------------------

    def record_deployment(self, pacticipant: str, version: str, environment: str) -> dict[str, Any]:
        """Record ``pacticipant`` ``version`` as deployed to ``environment``, replacing the previous one there."""
        name = _text("pacticipant", pacticipant)
        version_text = _text("version", version)
        env = _text("environment", environment)
        deployed_at = _now()
        with self._write() as conn:
            previous = conn.execute(
                "SELECT version FROM deployments WHERE pacticipant = ? AND environment = ? AND undeployed_at IS NULL",
                (name, env),
            ).fetchone()
            conn.execute(
                "UPDATE deployments SET undeployed_at = ? WHERE pacticipant = ? AND environment = ? AND undeployed_at IS NULL",
                (deployed_at, name, env),
            )
            conn.execute(
                "INSERT INTO deployments (pacticipant, version, environment, deployed_at) VALUES (?, ?, ?, ?)",
                (name, version_text, env, deployed_at),
            )
            self._register_version(conn, name, version_text, None)
        return {
            "pacticipant": name,
            "version": version_text,
            "environment": env,
            "deployed_at": deployed_at,
            "replaced": previous["version"] if previous else None,
        }

    def deployed_version(self, pacticipant: str, environment: str) -> str | None:
        """The version of ``pacticipant`` currently deployed in ``environment``, or None."""
        with self._lock:
            return self._deployed(self._conn, _text("pacticipant", pacticipant), _text("environment", environment))

    @staticmethod
    def _deployed(conn: sqlite3.Connection, pacticipant: str | None, environment: str | None) -> str | None:
        row = conn.execute(
            "SELECT version FROM deployments WHERE pacticipant = ? AND environment = ? AND undeployed_at IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (pacticipant, environment),
        ).fetchone()
        return row["version"] if row else None

    # -- specs -------------------------------------------------------------------

    def publish_spec(self, provider: str, version: str, spec: dict[str, Any] | str, branch: str | None = None) -> dict[str, Any]:
        """Publish the provider's OpenAPI document for ``version`` (used by the bi-directional fallback).

        Same immutability rule as contracts: same content is a no-op, different content conflicts.
        """
        import yaml

        from ..openapi import OpenAPIError, load_spec

        provider_text = _text("provider", provider)
        version_text = _text("version", version)
        branch_text = _text("branch", branch, required=False)
        if not isinstance(spec, (dict, str)):
            raise BrokerInputError("field 'spec' must be an OpenAPI document (object or YAML/JSON text)")
        try:
            # Text is parsed here, never passed on as a file path: a remote caller must not make
            # the broker read its local files.
            parsed = spec if isinstance(spec, dict) else yaml.safe_load(spec)
            if not isinstance(parsed, dict):
                raise BrokerInputError("field 'spec' must be an OpenAPI document (a mapping), not a scalar or list")
            document = load_spec(parsed)
        except yaml.YAMLError as exc:
            raise BrokerInputError(f"field 'spec' is not valid YAML/JSON: {exc}") from exc
        except OpenAPIError as exc:
            raise BrokerInputError(f"field 'spec' is not a valid OpenAPI document: {exc}") from exc
        body = json.dumps(document, sort_keys=True, separators=(",", ":"), default=str)
        content_hash = hashlib.sha256(body.encode()).hexdigest()
        with self._write() as conn:
            existing = conn.execute(
                "SELECT content_hash, branch, created_at FROM specs WHERE provider = ? AND version = ?",
                (provider_text, version_text),
            ).fetchone()
            if existing is not None:
                if existing["content_hash"] != content_hash:
                    raise BrokerConflictError(
                        f"{provider_text} {version_text} already has a different OpenAPI spec "
                        f"(published hash {_short(existing['content_hash'])}, new hash {_short(content_hash)}). "
                        "Versions are immutable: publish the change under a new version."
                    )
                return {
                    "provider": provider_text,
                    "version": version_text,
                    "branch": existing["branch"],
                    "content_hash": content_hash,
                    "created": False,
                    "created_at": existing["created_at"],
                }
            created_at = _now()
            conn.execute(
                "INSERT INTO specs (provider, version, branch, content_hash, body, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (provider_text, version_text, branch_text, content_hash, body, created_at),
            )
            self._register_version(conn, provider_text, version_text, branch_text)
        return {
            "provider": provider_text,
            "version": version_text,
            "branch": branch_text,
            "content_hash": content_hash,
            "created": True,
            "created_at": created_at,
        }

    def get_spec(self, provider: str, version: str) -> dict[str, Any] | None:
        """The OpenAPI document ``provider`` published for ``version``, or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT body FROM specs WHERE provider = ? AND version = ?",
                (_text("provider", provider), _text("version", version)),
            ).fetchone()
        return json.loads(row["body"]) if row else None

    # -- can-i-deploy ------------------------------------------------------------

    def can_i_deploy(self, pacticipant: str, version: str, environment: str) -> DeployDecision:
        """Is it safe to deploy ``pacticipant`` ``version`` to ``environment``?

        As a consumer: every provider it has a contract with must be undeployed in the environment,
        or its deployed version must have verified this exact contract (by content hash), or, when
        it never verified it, publish an OpenAPI spec the contract is compatible with. As a provider:
        every consumer deployed in the environment must have its contract verified by this version
        (or, with no verification on record, be compatible with this version's published spec).
        A recorded failed verification is never overridden by a spec. Unknown versions and any error
        in the spec check are a NO.
        """
        name = _text("pacticipant", pacticipant) or ""
        version_text = _text("version", version) or ""
        env = _text("environment", environment) or ""
        with self._read() as conn:
            known = conn.execute(
                "SELECT 1 FROM versions WHERE pacticipant = ? AND version = ?", (name, version_text)
            ).fetchone()
            if known is None:
                return DeployDecision(
                    ok=False,
                    pacticipant=name,
                    version=version_text,
                    environment=env,
                    rows=[],
                    reason=f"{name} {version_text} is unknown to the broker (never published, verified or deployed); "
                    "refusing to guess",
                )
            pending: list[tuple[str, str, str, str, str, str]] = []  # consumer, cv, provider, pv, hash, body
            rows: list[MatrixRow] = []
            for row in conn.execute(
                "SELECT provider, content_hash, body FROM contracts WHERE consumer = ? AND version = ? ORDER BY provider",
                (name, version_text),
            ).fetchall():
                provider_version = self._deployed(conn, row["provider"], env)
                if provider_version is None:
                    rows.append(
                        MatrixRow(name, version_text, row["provider"], "", True,
                                  f"{row['provider']} is not deployed in {env}; nothing to break there")
                    )
                else:
                    pending.append((name, version_text, row["provider"], provider_version, row["content_hash"], row["body"]))
            for row in conn.execute(
                "SELECT d.pacticipant AS consumer, d.version AS consumer_version, c.content_hash, c.body "
                "FROM deployments d JOIN contracts c ON c.consumer = d.pacticipant AND c.version = d.version "
                "WHERE d.environment = ? AND d.undeployed_at IS NULL AND c.provider = ? AND d.pacticipant != ? "
                "ORDER BY d.pacticipant",
                (env, name, name),
            ).fetchall():
                pending.append((row["consumer"], row["consumer_version"], name, version_text, row["content_hash"], row["body"]))
            evidence = [(item, self._evidence(conn, item[2], item[3], item[0], item[4])) for item in pending]
        for (consumer, cv, provider, pv, content_hash, body), (verification, spec_body) in evidence:
            rows.append(self._judge(consumer, cv, provider, pv, content_hash, body, verification, spec_body))
        ok = all(r.ok for r in rows)
        if not rows:
            reason = f"no contract involves {name} {version_text} with anything deployed in {env}"
        elif ok:
            reason = f"all {len(rows)} relationship(s) are safe"
        else:
            failed = sum(1 for r in rows if not r.ok)
            reason = f"{failed} of {len(rows)} relationship(s) are not safe"
        return DeployDecision(ok=ok, pacticipant=name, version=version_text, environment=env, rows=rows, reason=reason)

    @staticmethod
    def _evidence(conn: sqlite3.Connection, provider: str, provider_version: str, consumer: str,
                  content_hash: str) -> tuple[sqlite3.Row | None, str | None]:
        verification = conn.execute(
            "SELECT success, created_at FROM verifications WHERE provider = ? AND provider_version = ? AND consumer = ? "
            "AND content_hash = ? ORDER BY id DESC LIMIT 1",
            (provider, provider_version, consumer, content_hash),
        ).fetchone()
        spec = conn.execute(
            "SELECT body FROM specs WHERE provider = ? AND version = ?", (provider, provider_version)
        ).fetchone()
        return verification, (spec["body"] if spec else None)

    @staticmethod
    def _judge(consumer: str, consumer_version: str, provider: str, provider_version: str, content_hash: str,
               body: str, verification: sqlite3.Row | None, spec_body: str | None) -> MatrixRow:
        def row(ok: bool, reason: str) -> MatrixRow:
            return MatrixRow(consumer, consumer_version, provider, provider_version, ok, reason)

        if verification is not None:
            if verification["success"]:
                return row(True, f"verified by {provider} {provider_version} (contract {_short(content_hash)})")
            return row(
                False,
                f"verification of this contract by {provider} {provider_version} failed "
                f"(contract {_short(content_hash)}, recorded {verification['created_at']})",
            )
        if spec_body is None:
            return row(
                False,
                f"{provider} {provider_version} has never verified this contract (contract {_short(content_hash)}) "
                "and published no OpenAPI spec to check it against",
            )
        try:
            from ..openapi import check_compatibility

            contract = Contract.from_dict(json.loads(body))
            if contract.messages:
                ids = ", ".join(m.id for m in contract.messages)
                return row(
                    False,
                    f"{provider} {provider_version} has never verified this contract, and its OpenAPI spec cannot "
                    f"cover the message interaction(s) {ids}; a provider verification is required",
                )
            report = check_compatibility(contract, json.loads(spec_body))
        except Exception as exc:  # fail closed: an error in the fallback is a NO
            return row(False, f"bi-directional check against the {provider} {provider_version} OpenAPI failed: {exc}")
        if report.compatible:
            return row(True, f"compatible with provider OpenAPI (bi-directional), {provider} {provider_version}")
        first = report.errors[0]
        more = f" (+{len(report.errors) - 1} more)" if len(report.errors) > 1 else ""
        return row(
            False,
            f"never verified, and not compatible with the {provider} {provider_version} OpenAPI: "
            f"{first.interaction_id} {first.path}: {first.message}{more}",
        )

    # -- overviews -----------------------------------------------------------------

    def matrix(self, consumer: str | None = None, provider: str | None = None) -> list[dict[str, Any]]:
        """Every published contract with the verification results recorded for its content hash."""
        clauses, params = [], []
        if consumer:
            clauses.append("c.consumer = ?")
            params.append(_text("consumer", consumer))
        if provider:
            clauses.append("c.provider = ?")
            params.append(_text("provider", provider))
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                "SELECT c.id, c.consumer, c.version AS consumer_version, c.branch AS consumer_branch, c.provider, "
                "c.content_hash, c.created_at AS published_at, v.id AS vid, v.provider_version, v.success, "
                "v.created_at AS verified_at FROM contracts c LEFT JOIN verifications v "
                "ON v.consumer = c.consumer AND v.provider = c.provider AND v.content_hash = c.content_hash "
                f"{where} ORDER BY c.id, v.id",
                params,
            ).fetchall()
        return [
            {
                "consumer": r["consumer"],
                "consumer_version": r["consumer_version"],
                "consumer_branch": r["consumer_branch"],
                "provider": r["provider"],
                "provider_version": r["provider_version"],
                "content_hash": r["content_hash"],
                "success": None if r["success"] is None else bool(r["success"]),
                "published_at": r["published_at"],
                "verified_at": r["verified_at"],
            }
            for r in rows
        ]

    def pacticipants(self) -> list[dict[str, Any]]:
        """Every application the broker knows, with roles, versions and current deployments."""
        with self._read() as conn:
            names = [r["pacticipant"] for r in conn.execute(
                "SELECT DISTINCT pacticipant FROM versions ORDER BY pacticipant"
            ).fetchall()]
            consumers = {r[0] for r in conn.execute("SELECT DISTINCT consumer FROM contracts").fetchall()}
            providers = {r[0] for r in conn.execute("SELECT DISTINCT provider FROM contracts").fetchall()}
            providers |= {r[0] for r in conn.execute("SELECT DISTINCT provider FROM specs").fetchall()}
            out = []
            for name in names:
                versions = [r["version"] for r in conn.execute(
                    "SELECT version FROM versions WHERE pacticipant = ? ORDER BY rowid", (name,)
                ).fetchall()]
                deployed = {r["environment"]: r["version"] for r in conn.execute(
                    "SELECT environment, version FROM deployments WHERE pacticipant = ? AND undeployed_at IS NULL "
                    "ORDER BY environment", (name,)
                ).fetchall()}
                roles = [role for role, members in (("consumer", consumers), ("provider", providers)) if name in members]
                out.append({
                    "name": name,
                    "roles": roles,
                    "versions": versions,
                    "latest_version": versions[-1] if versions else None,
                    "deployed": deployed,
                })
        return out

    def deployments(self) -> list[dict[str, Any]]:
        """What is deployed now: one entry per environment and application."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT environment, pacticipant, version, deployed_at FROM deployments WHERE undeployed_at IS NULL "
                "ORDER BY environment, pacticipant"
            ).fetchall()
        return [dict(r) for r in rows]

    def pairs(self, *, max_rows: int = 10) -> list[dict[str, Any]]:
        """Every consumer/provider pair with its results, newest contract first (for the HTML page).

        One row per contract content and provider version, with the latest result. What is deployed
        together in an environment always has a row, even if that provider version never verified it.
        """
        with self._read() as conn:
            live: dict[str, dict[str, list[str]]] = {}  # pacticipant -> version -> environments
            for d in conn.execute(
                "SELECT pacticipant, version, environment FROM deployments WHERE undeployed_at IS NULL ORDER BY environment"
            ).fetchall():
                live.setdefault(d["pacticipant"], {}).setdefault(d["version"], []).append(d["environment"])
            names = conn.execute("SELECT DISTINCT consumer, provider FROM contracts ORDER BY consumer, provider").fetchall()
            return [
                self._pair(conn, n["consumer"], n["provider"], live.get(n["consumer"], {}), live.get(n["provider"], {}), max_rows)
                for n in names
            ]

    @staticmethod
    def _pair(conn: sqlite3.Connection, consumer: str, provider: str, consumer_live: dict[str, list[str]],
              provider_live: dict[str, list[str]], max_rows: int) -> dict[str, Any]:
        versions: dict[str, list[dict[str, Any]]] = {}  # content hash -> consumer versions, newest first
        for c in conn.execute(
            "SELECT version, branch, content_hash FROM contracts WHERE consumer = ? AND provider = ? ORDER BY id DESC",
            (consumer, provider),
        ).fetchall():
            versions.setdefault(c["content_hash"], []).append(
                {"version": c["version"], "branch": c["branch"], "deployed": consumer_live.get(c["version"], [])}
            )
        latest: dict[str, dict[str, sqlite3.Row]] = {}  # content hash -> provider version -> latest result
        passed: set[str] = set()
        for v in conn.execute(
            "SELECT id, content_hash, provider_version, success, created_at FROM verifications "
            "WHERE consumer = ? AND provider = ? ORDER BY id DESC",
            (consumer, provider),
        ).fetchall():
            latest.setdefault(v["content_hash"], {}).setdefault(v["provider_version"], v)
            if v["success"]:
                passed.add(v["content_hash"])
        rows = []
        for content_hash, published in versions.items():
            environments = {env for v in published for env in v["deployed"]}
            together = {pv for pv, envs in provider_live.items() if environments & set(envs)}
            results = latest.get(content_hash, {})
            unverified = sorted(together - set(results)) or ([] if results else [None])
            shown = [v for i, v in enumerate(published) if i < 3 or v["deployed"]]
            for provider_version in [*unverified, *results]:
                result = results.get(provider_version) if provider_version else None
                rows.append({
                    "content_hash": content_hash,
                    "consumer_versions": shown,
                    "more_versions": len(published) - len(shown),
                    "provider_version": provider_version,
                    "provider_deployed": provider_live.get(provider_version, []) if provider_version else [],
                    "success": bool(result["success"]) if result else None,
                    "verified_at": result["created_at"] if result else None,
                    "pending": content_hash not in passed,
                    "together": provider_version in together,
                    "id": result["id"] if result else None,
                    "reason": "",
                })
        kept = [r for i, r in enumerate(rows) if i < max_rows or r["together"]]
        for row in kept:
            if row["success"] is False:
                stored = conn.execute("SELECT results FROM verifications WHERE id = ?", (row["id"],)).fetchone()
                row["reason"] = _failure_reason(stored["results"])
        return {"consumer": consumer, "provider": provider, "rows": kept, "hidden": len(rows) - len(kept)}
