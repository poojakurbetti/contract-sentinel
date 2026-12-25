"""Webhooks: the broker tells other systems that a contract changed or a verification was recorded.

The URLs belong to the operator who starts the broker; nothing a client sends can add or change
one. Delivery is best effort and never delays or fails the request that caused it: each URL has
its own background thread and a bounded in-memory queue, so events still queued when the broker
stops may be lost.

A URL can itself be a secret (chat services put a key in the path), so logs name only its scheme
and host. Redirects are not followed. With a secret, ``X-ContractSentinel-Signature`` is
``sha256=<hex HMAC-SHA256 of the raw request body>``.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import logging
import queue
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from .. import __version__

__all__ = ["CONTRACT_CHANGED", "VERIFICATION_RECORDED", "WebhookSender", "signature"]

CONTRACT_CHANGED = "contract_content_changed"
VERIFICATION_RECORDED = "verification_recorded"

log = logging.getLogger("contractsentinel.broker.webhooks")


def signature(secret: str, body: bytes) -> str:
    """The ``X-ContractSentinel-Signature`` value for ``body``; compare it with ``hmac.compare_digest``."""
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # urllib then raises HTTPError with the 3xx status


def _safe_name(url: str) -> str:
    """``url`` without its path, query or credentials: safe to log. ValueError when it cannot be used."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        host, port, parts = None, None, urlsplit("")
    if parts.scheme not in ("http", "https") or not host or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError("a webhook must be an absolute http:// or https:// URL")
    if parts.username is not None or parts.password is not None:
        raise ValueError(f"the webhook URL for {host} must not contain a user name or password; use the signature instead")
    return f"{parts.scheme}://{host}" + (f":{port}" if port else "")


class WebhookSender:
    """Posts events to every URL in ``urls``. ``send`` returns at once; ``close`` waits for what is queued.

    A connection error, a timeout, HTTP 429 and 5xx are tried again, ``attempts`` times in all, after
    ``retry_delay`` seconds and then twice as long each time. Any other answer is final.
    """

    def __init__(self, urls: Iterable[str], *, secret: str | None = None, timeout: float = 5.0, attempts: int = 3,
                 retry_delay: float = 1.0, max_queued: int = 1000) -> None:
        self._secret = secret or None
        self._timeout = timeout
        self._attempts = max(1, attempts)
        self._retry_delay = retry_delay
        self._opener = urllib.request.build_opener(_NoRedirects)
        self._closing = threading.Event()
        self._targets = [_Target(self, url, _safe_name(url), max_queued) for url in dict.fromkeys(urls)]

    @property
    def names(self) -> list[str]:
        """The targets, safe to print (scheme and host only)."""
        return [target.name for target in self._targets]

    def __repr__(self) -> str:
        return f"WebhookSender({self.names!r})"

    def send(self, event: str, data: dict[str, Any]) -> None:
        """Queue ``event`` for every URL. Never blocks and never raises because of a target."""
        delivery = str(uuid.uuid4())
        sent_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        body = json.dumps({"event": event, "delivery": delivery, "sent_at": sent_at, "data": data}).encode()
        headers = {
            "Content-Type": "application/json",
            "User-Agent": f"contractsentinel/{__version__}",
            "X-ContractSentinel-Event": event,
            "X-ContractSentinel-Delivery": delivery,
        }
        if self._secret:
            headers["X-ContractSentinel-Signature"] = signature(self._secret, body)
        for target in self._targets:
            target.put(event, body, headers)

    def close(self, timeout: float = 10.0) -> None:
        """Stop: deliver what is queued without further retries, for at most ``timeout`` seconds."""
        self._closing.set()
        deadline = time.monotonic() + timeout
        for target in self._targets:
            target.stop(max(0.0, deadline - time.monotonic()))

    def _deliver(self, url: str, name: str, event: str, body: bytes, headers: dict[str, str]) -> None:
        for attempt in range(1, self._attempts + 1):
            problem, final = self._post(url, body, headers)
            if problem is None:
                return
            if final or attempt == self._attempts or self._closing.is_set():
                log.warning("webhook %s to %s failed: %s (attempt %d of %d, giving up)",
                            event, name, problem, attempt, self._attempts)
                return
            self._closing.wait(self._retry_delay * 2 ** (attempt - 1))

    def _post(self, url: str, body: bytes, headers: dict[str, str]) -> tuple[str | None, bool]:
        """Send once. Returns (problem or None, whether trying again is pointless)."""
        try:
            request = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with self._opener.open(request, timeout=self._timeout):
                return None, True
        except urllib.error.HTTPError as exc:
            exc.close()
            return f"HTTP {exc.code}", not (exc.code == 429 or exc.code >= 500)
        except (OSError, http.client.HTTPException) as exc:
            # Only the type: the text of some errors repeats the URL.
            reason = getattr(exc, "reason", None)
            return type(reason if isinstance(reason, Exception) else exc).__name__, False
        except Exception as exc:  # a webhook must never take the broker down
            return type(exc).__name__, True


class _Target:
    """One URL: its queue and the thread that empties it, started with the first event."""

    def __init__(self, sender: WebhookSender, url: str, name: str, max_queued: int) -> None:
        self.name = name
        self._sender = sender
        self._url = url
        self._queue: queue.Queue[tuple[str, bytes, dict[str, str]] | None] = queue.Queue(max_queued)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def put(self, event: str, body: bytes, headers: dict[str, str]) -> None:
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name=f"webhook:{self.name}", daemon=True)
                self._thread.start()
        try:
            self._queue.put_nowait((event, body, headers))
        except queue.Full:
            log.warning("webhook %s to %s dropped: %d events are already waiting", event, self.name, self._queue.maxsize)

    def stop(self, timeout: float) -> None:
        if self._thread is None:
            return
        try:
            self._queue.put(None, timeout=timeout)
        except queue.Full:
            return
        self._thread.join(timeout)

    def _run(self) -> None:
        while (item := self._queue.get()) is not None:
            self._sender._deliver(self._url, self.name, *item)
