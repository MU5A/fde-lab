"""Fixtures for the local inference tests: a scripted stand-in for Ollama on a loopback port.

The stand-in is a real HTTP server, so the client's timeouts, redirects and proxy handling are
tested over a socket and not inside a mock.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from fde_lab.inference.triage import record_facts_from_dataset
from fde_lab.pii.detect import Roster

RECORDING = Path(__file__).parent / "data" / "qwen2.5-0.5b-q4km-test.jsonl"

# (path, parsed body) -> (status, headers, body bytes)
Script = Callable[[str, dict], tuple[int, dict, bytes]]


def ollama_reply(content: str, eval_count: int = 7, eval_ns: int = 70_000_000) -> bytes:
    return json.dumps(
        {
            "model": "qwen2.5:0.5b",
            "message": {"role": "assistant", "content": content},
            "done": True,
            "eval_count": eval_count,
            "eval_duration": eval_ns,
            "total_duration": 2 * eval_ns,
        }
    ).encode()


class FakeOllama:
    def __init__(self):
        self.requests: list[tuple[str, dict]] = []
        self.script: Script = lambda path, body: (200, {}, ollama_reply("{}"))
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else {}
                fake.requests.append((self.path, body))
                status, headers, payload = fake.script(self.path, body)
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = _answer

            def log_message(self, *args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake_ollama():
    server = FakeOllama()
    yield server
    server.close()


@pytest.fixture
def slow(fake_ollama):
    def script(path, body):
        time.sleep(1.0)
        return 200, {}, ollama_reply("{}")

    fake_ollama.script = script
    return fake_ollama


@pytest.fixture(scope="session")
def roster(dataset):
    return Roster.from_dataset(dataset["members"], dataset["users"])


@pytest.fixture(scope="session")
def records(dataset):
    return record_facts_from_dataset(dataset)
