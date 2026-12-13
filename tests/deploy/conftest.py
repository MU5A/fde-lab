"""Fixtures for the deploy tests: the simulated identity provider, free ports, a config per test.

Every test that deploys gets its own state directory, and teardown stops whatever it left
running and fails the test if any process of ours outlives it.
"""

from __future__ import annotations

import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from fde_lab.deploy import process
from fde_lab.deploy.config import parse
from fde_lab.deploy.deploy import down
from fde_lab.deploy.idp import SimulatedIdp
from fde_lab.deploy.state import State


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="session")
def idp():
    server = SimulatedIdp().start()
    yield server
    server.stop()


@pytest.fixture
def raw_config(tmp_path, idp):
    return {
        "state_dir": str(tmp_path / "state"),
        "issuer": idp.issuer,
        "port": free_port(),
        "candidate_port": free_port(),
        "worker_interval_seconds": 0.2,
        "ready_timeout_seconds": 20,
    }


@pytest.fixture
def make_config(raw_config, tmp_path):
    """Build a config for this test's state directory. Teardown stops whatever the test left
    running, and fails the test if any process of ours is still alive after that."""

    def _make(release: str = "r1", **overrides):
        return parse({**raw_config, **overrides}, release, tmp_path)

    yield _make
    cfg = _make()
    state = State(cfg.state_dir)
    if not state.root.exists():
        return
    down(cfg)
    leftovers = process.ours_on_this_host(state)
    for pid, _service in leftovers:
        process.stop_pid(pid)
    assert leftovers == [], f"processes outlived the test: {leftovers}"


@pytest.fixture
def config(make_config):
    return make_config()


class ForeignServer:
    """Something that is not ours, holding a port and answering /healthz with 200."""

    def __init__(self, port: int, body: bytes = b'{"status": "ok"}'):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
