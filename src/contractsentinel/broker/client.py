"""Talk to a remote broker over HTTP with the same methods and return types as ``BrokerStore``."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from .. import __version__
from ..contract import Contract
from .store import (
    BrokerAuthError,
    BrokerConflictError,
    BrokerError,
    BrokerInputError,
    BrokerStore,
    ContractToVerify,
    DeployDecision,
)

__all__ = ["DEFAULT_BROKER_PATH", "RemoteBroker", "open_broker"]

DEFAULT_BROKER_PATH = ".contractsentinel/broker.db"


def _segment(value: str) -> str:
    return quote(str(value), safe="")


class RemoteBroker:
    """A broker served by ``contractsentinel broker serve``; mirrors :class:`BrokerStore`.

    HTTP errors become exceptions: 400 -> :class:`BrokerInputError`, 401/403 ->
    :class:`BrokerAuthError`, 409 -> :class:`BrokerConflictError`, anything else (and an
    unreachable server) -> :class:`BrokerError`.
    """

    def __init__(self, url: str, token: str | None = None, *, timeout: float = 10.0,
                 transport: httpx.BaseTransport | None = None) -> None:
        self.url = url.rstrip("/")
        headers = {"Accept": "application/json", "User-Agent": f"contractsentinel/{__version__}"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.Client(base_url=self.url, headers=headers, timeout=timeout, transport=transport)

    def close(self) -> None:
        """Close the HTTP connection pool."""
        self._client.close()

    def __enter__(self) -> RemoteBroker:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"RemoteBroker({self.url!r})"

    def _request(self, method: str, path: str, *, json: Any = None, params: Any = None,
                 allow_404: bool = False) -> Any:
        try:
            response = self._client.request(method, path, json=json, params=params)
        except httpx.HTTPError as exc:
            raise BrokerError(f"broker not reachable at {self.url}: {exc}") from exc
        if allow_404 and response.status_code == 404:
            return None
        if response.status_code >= 400:
            try:
                message = str(response.json().get("error") or response.text)
            except (ValueError, AttributeError):
                message = response.text[:300] or response.reason_phrase
            status = response.status_code
            if status in (401, 403):
                raise BrokerAuthError(
                    f"broker at {self.url} rejected the request ({status}): {message}. "
                    "Pass the right token (--token or CONTRACTSENTINEL_BROKER_TOKEN)."
                )
            if status == 409:
                raise BrokerConflictError(message)
            if status in (400, 422):
                raise BrokerInputError(message)
            raise BrokerError(f"broker error {status} on {method} {path}: {message}")
        try:
            return response.json()
        except ValueError as exc:
            raise BrokerError(f"broker at {self.url} returned a non-JSON response to {method} {path}") from exc

    # -- same API as BrokerStore -------------------------------------------------

    def health(self) -> dict[str, Any]:
        """``GET /health`` (no token needed)."""
        return self._request("GET", "/health")

    def publish_contract(self, contract: Contract | dict[str, Any], version: str, branch: str | None = None) -> dict[str, Any]:
        """``POST /contracts``; see :meth:`BrokerStore.publish_contract`."""
        body = contract.to_dict() if isinstance(contract, Contract) else contract
        return self._request("POST", "/contracts", json={"contract": body, "version": version, "branch": branch})

    def get_contract(self, consumer: str, provider: str, version: str) -> Contract | None:
        """``GET /contracts/...``; None when the broker has no such contract."""
        data = self._request(
            "GET", f"/contracts/{_segment(consumer)}/{_segment(provider)}/{_segment(version)}", allow_404=True
        )
        return None if data is None else Contract.from_dict(data)

    def contracts_for_verification(self, provider: str, branches: tuple[str, ...] | list[str] = ("main",)) -> list[ContractToVerify]:
        """``GET /providers/{provider}/contracts-for-verification``."""
        if isinstance(branches, str):
            branches = (branches,)
        data = self._request(
            "GET", f"/providers/{_segment(provider)}/contracts-for-verification", params=[("branch", b) for b in branches]
        )
        return [ContractToVerify.from_dict(item) for item in data.get("contracts") or []]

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
        """``POST /verifications``; see :meth:`BrokerStore.record_verification`."""
        return self._request(
            "POST",
            "/verifications",
            json={
                "provider": provider,
                "provider_version": provider_version,
                "consumer": consumer,
                "content_hash": content_hash,
                "success": success,
                "results": results,
                "branch": branch,
            },
        )

    def record_deployment(self, pacticipant: str, version: str, environment: str) -> dict[str, Any]:
        """``POST /deployments``; see :meth:`BrokerStore.record_deployment`."""
        return self._request(
            "POST", "/deployments", json={"pacticipant": pacticipant, "version": version, "environment": environment}
        )

    def deployed_version(self, pacticipant: str, environment: str) -> str | None:
        """``GET /deployed-version``; None when nothing is deployed there."""
        data = self._request("GET", "/deployed-version", params={"pacticipant": pacticipant, "environment": environment})
        return data.get("version")

    def publish_spec(self, provider: str, version: str, spec: dict[str, Any] | str, branch: str | None = None) -> dict[str, Any]:
        """``POST /specs``; see :meth:`BrokerStore.publish_spec`."""
        return self._request("POST", "/specs", json={"provider": provider, "version": version, "spec": spec, "branch": branch})

    def get_spec(self, provider: str, version: str) -> dict[str, Any] | None:
        """``GET /specs/{provider}/{version}``; None when none was published."""
        return self._request("GET", f"/specs/{_segment(provider)}/{_segment(version)}", allow_404=True)

    def can_i_deploy(self, pacticipant: str, version: str, environment: str) -> DeployDecision:
        """``GET /can-i-deploy``; see :meth:`BrokerStore.can_i_deploy`."""
        data = self._request(
            "GET", "/can-i-deploy", params={"pacticipant": pacticipant, "version": version, "environment": environment}
        )
        return DeployDecision.from_dict(data)

    def matrix(self, consumer: str | None = None, provider: str | None = None) -> list[dict[str, Any]]:
        """``GET /matrix``; see :meth:`BrokerStore.matrix`."""
        params = {k: v for k, v in (("consumer", consumer), ("provider", provider)) if v}
        return list(self._request("GET", "/matrix", params=params).get("matrix") or [])

    def pacticipants(self) -> list[dict[str, Any]]:
        """``GET /pacticipants``; see :meth:`BrokerStore.pacticipants`."""
        return list(self._request("GET", "/pacticipants").get("pacticipants") or [])


def open_broker(target: str | None = None, token: str | None = None) -> BrokerStore | RemoteBroker:
    """Open a broker: ``http(s)://...`` gives a :class:`RemoteBroker`; anything else is a SQLite file path.

    ``target`` defaults to ``$CONTRACTSENTINEL_BROKER``, then ``.contractsentinel/broker.db`` (parent
    directories are created). ``token`` defaults to ``$CONTRACTSENTINEL_BROKER_TOKEN``.
    """
    target = target or os.environ.get("CONTRACTSENTINEL_BROKER") or DEFAULT_BROKER_PATH
    if token is None:
        token = os.environ.get("CONTRACTSENTINEL_BROKER_TOKEN") or None
    if target.startswith(("http://", "https://")):
        return RemoteBroker(target, token)
    if target != ":memory:":
        try:
            Path(target).expanduser().parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise BrokerError(f"cannot create the directory for broker database {target}: {exc}") from exc
        target = str(Path(target).expanduser())
    return BrokerStore(target)
