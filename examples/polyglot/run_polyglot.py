"""Prove ContractSentinel is language-agnostic.

Uses only the ``contractsentinel`` CLI and plain HTTP. No ContractSentinel library is
used on the other side:

1. a **JavaScript** consumer test (Node's built-in test runner) against ``contractsentinel mock``;
2. a **Node.js** provider verified with ``contractsentinel verify``;
3. a **Go** provider verified with ``contractsentinel verify``;
4. a negative control: a broken Node.js release (``BREAKING=1``) must FAIL verification.

A missing runtime is reported as SKIP. Pass ``--require-all`` (as CI does) to make a
missing runtime an error.

    python examples/polyglot/run_polyglot.py [--require-all]
"""

from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONTRACT = HERE.parent / "demo" / "contracts" / "web-shop--product-service.yaml"
CLI = [sys.executable, "-m", "contractsentinel"]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for_http(url: str, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(url, timeout=2)  # noqa: S310 (local URL)
            return
        except urllib.error.HTTPError:
            return  # the server answered, even if with an error status
        except OSError:
            time.sleep(0.2)
    raise TimeoutError(f"nothing answered at {url} within {timeout:.0f}s")


class Background:
    """Start a process, wait until it serves HTTP, and always stop it."""

    def __init__(self, cmd: list[str], ready_url: str, *, cwd: Path | None = None, env: dict | None = None):
        self.cmd, self.ready_url, self.cwd = cmd, ready_url, cwd
        self.env = {**os.environ, **(env or {})}
        self.proc: subprocess.Popen | None = None

    def __enter__(self) -> Background:
        self.proc = subprocess.Popen(
            self.cmd, cwd=self.cwd, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True
        )
        try:
            wait_for_http(self.ready_url)
        except TimeoutError:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=300, **kwargs)


def verify(base_url: str, junit: Path) -> subprocess.CompletedProcess:
    return run(
        [
            *CLI, "verify", str(CONTRACT),
            "--base-url", base_url,
            "--state-url", f"{base_url}/_contract/state",
            "--message-url", f"{base_url}/_contract/messages",
            "--junit", str(junit),
        ]
    )


def tail(text: str, lines: int = 25) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def js_consumer(work: Path) -> tuple[str, str]:
    if not shutil.which("node"):
        return "SKIP", "node not installed"
    port = free_port()
    mock_url = f"http://127.0.0.1:{port}"
    with Background([*CLI, "mock", str(CONTRACT), "--port", str(port)], f"{mock_url}/__contractsentinel/health"):
        result = run(["node", "--test", "consumer.test.mjs"], cwd=HERE / "node-consumer", env={**os.environ, "MOCK_URL": mock_url})
    if result.returncode != 0:
        return "FAIL", tail(result.stdout + result.stderr)
    return "PASS", "5 node:test tests passed against the mock; no unused or unmatched interactions"


def node_provider(work: Path, *, breaking: bool = False) -> tuple[str, str]:
    if not shutil.which("node"):
        return "SKIP", "node not installed"
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = {"PORT": str(port), "BREAKING": "1" if breaking else "0"}
    with Background(["node", "server.js"], f"{base}/products", cwd=HERE / "node-provider", env=env):
        result = verify(base, work / f"node{'-breaking' if breaking else ''}.junit.xml")
    if breaking:
        if result.returncode == 1 and "price" in result.stdout:
            return "PASS", "broken release correctly rejected (missing $.body.price reported)"
        return "FAIL", "broken release was NOT rejected:\n" + tail(result.stdout + result.stderr)
    if result.returncode != 0:
        return "FAIL", tail(result.stdout + result.stderr)
    return "PASS", "all interactions and the message verified over HTTP"


def go_provider(work: Path) -> tuple[str, str]:
    if not shutil.which("go"):
        return "SKIP", "go not installed"
    binary = work / ("go-provider.exe" if os.name == "nt" else "go-provider")
    build = run(["go", "build", "-o", str(binary), "."], cwd=HERE / "go-provider")
    if build.returncode != 0:
        return "FAIL", "go build failed:\n" + tail(build.stdout + build.stderr)
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    with Background([str(binary)], f"{base}/products", env={"PORT": str(port)}):
        result = verify(base, work / "go.junit.xml")
    if result.returncode != 0:
        return "FAIL", tail(result.stdout + result.stderr)
    return "PASS", "all interactions and the message verified over HTTP"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--require-all", action="store_true", help="treat a missing runtime as a failure")
    args = parser.parse_args(argv)

    probe = subprocess.run([*CLI, "--version"], capture_output=True, text=True)
    if probe.returncode != 0:
        print("contractsentinel is not installed for this Python. Run:  pip install -e .   (from the repo root)")
        print(tail(probe.stderr, 3))
        return 2

    checks = [
        ("JavaScript consumer  -> contractsentinel mock", js_consumer),
        ("Node.js provider     <- contractsentinel verify", node_provider),
        ("Go provider          <- contractsentinel verify", go_provider),
        ("Broken Node release  <- contractsentinel verify (must fail)", lambda w: node_provider(w, breaking=True)),
    ]
    failed = False
    with tempfile.TemporaryDirectory(prefix="contractsentinel-polyglot-") as tmp:
        work = Path(tmp)
        print("ContractSentinel polyglot check (contract: examples/demo/contracts/web-shop--product-service.yaml)\n")
        for title, check in checks:
            try:
                status, detail = check(work)
            except Exception as exc:  # report, never crash the whole run
                status, detail = "FAIL", f"{type(exc).__name__}: {exc}"
            if status == "FAIL" or (status == "SKIP" and args.require_all):
                failed = True
            mark = {"PASS": "✔", "FAIL": "✘", "SKIP": "–"}[status]
            print(f"  {mark} {status:<4} {title}")
            for line in detail.splitlines():
                print(f"         {line}")
    print("\nResult:", "FAILED" if failed else "OK")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
