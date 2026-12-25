"""Tests for broker webhooks: what is sent, retries, signing, and that nothing leaks or fails a publish."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.testclient import TestClient

from contractsentinel._server import BackgroundServer, free_port
from contractsentinel.broker import BrokerStore, RemoteBroker, WebhookSender, create_broker_app
from contractsentinel.cli import main
from contractsentinel.contract import Contract

SECRET = "wh-s3cret"


def contract(field: str = "name") -> Contract:
    return Contract.from_dict({
        "consumer": "web",
        "provider": "shop",
        "interactions": [{
            "id": "get-product",
            "request": {"method": "GET", "path": "/products/10"},
            "response": {"status": 200, "body": {field: {"$type": "string", "$example": "x"}}},
        }],
    })


class Receiver:
    """A webhook endpoint that answers with ``statuses`` in turn, then 200."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str], bytes]] = []
        self.statuses: list[int] = []
        self.app = Starlette(routes=[Route("/{path:path}", self.handle, methods=["POST", "GET"])])
        self.url = ""

    async def handle(self, request: Request) -> Response:
        self.calls.append((request.url.path, dict(request.headers), await request.body()))
        status = self.statuses.pop(0) if self.statuses else 200
        return Response(status_code=status, headers={"Location": "/redirected"} if status == 302 else None)

    @property
    def events(self) -> list[dict[str, Any]]:
        return [json.loads(body) for _, _, body in self.calls]


@pytest.fixture()
def receiver() -> Iterator[Receiver]:
    target = Receiver()
    with BackgroundServer(target.app) as server:
        target.url = server.url
        yield target


def deliver(url: str, **options: Any) -> None:
    sender = WebhookSender([url], retry_delay=0.01, **options)
    sender.send("verification_recorded", {"consumer": "web"})
    wait_until_idle(sender)
    sender.close()


def wait_until_idle(sender: WebhookSender) -> None:
    """Let retries finish: ``close`` on its own would cut them short."""
    for target in sender._targets:
        target._queue.put(None)
        assert target._thread is not None
        target._thread.join(10)


def test_broker_sends_changed_contracts_and_verifications(receiver: Receiver) -> None:
    sender = WebhookSender([receiver.url + "/hook"], secret=SECRET)
    first, changed = contract(), contract("title")
    with BrokerStore() as store, TestClient(create_broker_app(store, webhooks=sender)) as api:
        def publish(item: Contract, version: str, branch: str) -> None:
            assert api.post("/contracts", json={"contract": item.to_dict(), "version": version, "branch": branch}).status_code < 300

        publish(first, "1", "main")
        publish(first, "1", "main")  # published again: nothing new
        publish(first, "2", "main")  # a new version with the same content
        publish(first, "3", "feature")  # a new branch with the same content
        publish(changed, "4", "feature")
        publish(changed, "4", "main")  # merged: new for main
        assert api.post("/contracts", json={"contract": {}, "version": "9"}).status_code == 400
        api.post("/verifications", json={"provider": "shop", "provider_version": "10", "consumer": "web",
                                         "content_hash": changed.content_hash(), "success": False,
                                         "results": {"internal": "detail"}, "webhook": "http://attacker.test/"})
    # leaving the TestClient ran the shutdown, which delivered everything queued
    events = receiver.events
    assert [(e["event"], e["data"].get("version"), e["data"]["branch"]) for e in events] == [
        ("contract_content_changed", "1", "main"),
        ("contract_content_changed", "4", "feature"),
        ("contract_content_changed", "4", "main"),
        ("verification_recorded", None, None),
    ]
    assert events[1]["data"]["content_hash"] == changed.content_hash()
    assert events[3]["data"]["success"] is False and events[3]["data"]["provider_version"] == "10"
    assert "internal" not in json.dumps(events[3])
    for path, headers, body in receiver.calls:
        assert path == "/hook" and headers["content-type"] == "application/json"
        expected = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        assert hmac.compare_digest(headers["x-contractsentinel-signature"], expected)
        assert headers["x-contractsentinel-event"] == json.loads(body)["event"]
        assert headers["x-contractsentinel-delivery"] == json.loads(body)["delivery"]


@pytest.mark.parametrize(("statuses", "calls"), [
    ([500, 429], 3),  # tried again, then accepted
    ([500, 503, 500, 500], 3),  # limited
    ([404], 1),  # tried once
    ([302], 1),  # not followed
])
def test_retries(receiver: Receiver, statuses: list[int], calls: int) -> None:
    receiver.statuses = list(statuses)
    deliver(receiver.url + "/hook")
    assert [path for path, _, _ in receiver.calls] == ["/hook"] * calls
    assert len({body for _, _, body in receiver.calls}) == 1  # the same delivery id each time
    assert "x-contractsentinel-signature" not in receiver.calls[0][1]


def test_a_dead_or_slow_webhook_never_fails_or_delays_a_publish() -> None:
    async def hang(request: Request) -> Response:
        time.sleep(1.5)
        return Response()

    with BackgroundServer(Starlette(routes=[Route("/", hang, methods=["POST"])])) as slow, BrokerStore() as store:
        sender = WebhookSender([f"http://127.0.0.1:{free_port()}/", slow.url], timeout=0.2, attempts=2, retry_delay=0.01)
        with BackgroundServer(create_broker_app(store, webhooks=sender)) as server, RemoteBroker(server.url) as broker:
            started = time.monotonic()
            assert broker.publish_contract(contract(), "1", "main")["created"] is True
            assert time.monotonic() - started < 1.0
        sender.send = None  # type: ignore[method-assign, assignment]  # even a broken sender
        assert TestClient(create_broker_app(store, webhooks=sender)).post(
            "/contracts", json={"contract": contract("title").to_dict(), "version": "2"}).status_code == 201


def test_logs_never_hold_the_secret_or_the_url(receiver: Receiver, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    receiver.statuses = [500, 500, 500]
    deliver(receiver.url + "/services/T0KEN?key=K3Y", secret=SECRET)
    deliver(f"http://127.0.0.1:{free_port()}/services/T0KEN", secret=SECRET)
    deliver(receiver.url + "/T0KEN-\u00e9", secret=SECRET)  # cannot be sent at all
    text = caplog.text
    assert "HTTP 500 (attempt 3 of 3, giving up)" in text and "ConnectionRefusedError" in text
    assert receiver.url in text
    for secret in ("T0KEN", "K3Y", SECRET):
        assert secret not in text
    assert "T0KEN" not in repr(WebhookSender(["https://chat.test/T0KEN"], secret=SECRET))


def test_a_full_queue_drops_events_with_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    sender = WebhookSender([f"http://127.0.0.1:{free_port()}/"], max_queued=1, attempts=2, retry_delay=30)
    for _ in range(4):
        sender.send("verification_recorded", {})
    assert "dropped: 1 events are already waiting" in caplog.text
    started = time.monotonic()
    sender.close()  # cuts the 30 second wait short
    assert time.monotonic() - started < 5
    WebhookSender(["http://unused.test/"]).close()


@pytest.mark.parametrize("url", ["ftp://x/", "hook", "http://", "http://h:99999/", "http://h/a b", "https://me:pw@h.test/"])
def test_bad_urls_are_refused_without_repeating_them(url: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["broker", "serve", "--webhook", url]) == 2
    err = capsys.readouterr().err
    assert "webhook" in err and "me:pw" not in err


def test_broker_serve_delivers_before_it_stops(receiver: Receiver, tmp_path: Path) -> None:
    """The real command: URL and secret from the environment, stopped with SIGTERM right after a publish."""
    port = free_port()
    env = {**os.environ, "CONTRACTSENTINEL_WEBHOOKS": receiver.url + "/T0KEN", "CONTRACTSENTINEL_WEBHOOK_SECRET": SECRET}
    process = subprocess.Popen(
        [sys.executable, "-m", "contractsentinel", "broker", "serve", "--db", str(tmp_path / "b.db"), "--port", str(port)],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                httpx.get(f"http://127.0.0.1:{port}/health")
                break
            except httpx.TransportError:
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(0.1)
        with RemoteBroker(f"http://127.0.0.1:{port}") as broker:
            broker.publish_contract(contract(), "1", "main")
        process.send_signal(signal.SIGTERM)
        output = process.communicate(timeout=20)[0]
    finally:
        process.kill()
    assert [e["event"] for e in receiver.events] == ["contract_content_changed"]
    assert f"webhooks (signed): {receiver.url}" in output and "T0KEN" not in output and SECRET not in output
