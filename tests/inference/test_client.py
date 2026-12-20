"""The model client: loopback only, bounded in time, and every failure becomes a code."""

from __future__ import annotations

import socket

import pytest

from fde_lab.inference.client import (
    ModelUnavailable,
    NotLoopback,
    OllamaClient,
    check_loopback,
)

from .conftest import ollama_reply

SCHEMA = {"type": "object"}


class TestOnlyLoopback:
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:11434",
            "http://127.0.0.1:11434/",
            "http://127.9.9.9:1",
            "http://[::1]:80",
        ],
    )
    def test_loopback_addresses_are_accepted(self, url):
        assert check_loopback(url) == url.rstrip("/")

    @pytest.mark.parametrize(
        ("url", "code"),
        [
            ("https://127.0.0.1:11434", "scheme"),
            ("ftp://127.0.0.1", "scheme"),
            ("http://localhost:11434", "not_an_ip_address"),
            ("http://127.0.0.1.nip.io:11434", "not_an_ip_address"),
            ("http://10.0.0.5:11434", "not_loopback"),
            ("http://0.0.0.0:11434", "not_loopback"),
            ("http://[::]:11434", "not_loopback"),
            ("http://169.254.169.254", "not_loopback"),
            ("http://user:pw@127.0.0.1:11434", "userinfo"),
            ("http://127.0.0.1:11434/v1", "path"),
            ("http://127.0.0.1:11434/?next=http://10.0.0.5", "path"),
            ("http://127.0.0.1:99999", "port"),
        ],
    )
    def test_anything_else_is_refused_before_a_socket_opens(self, url, code):
        with pytest.raises(NotLoopback) as err:
            OllamaClient(url)
        assert str(err.value) == code


class TestChat:
    def test_sends_the_schema_greedy_and_unstreamed_and_reads_the_counts(self, fake_ollama):
        fake_ollama.script = lambda path, body: (200, {}, ollama_reply('{"a": 1}', 9, 90))
        reply = OllamaClient(fake_ollama.url).chat("sys", "user text", SCHEMA)
        assert (reply.text, reply.eval_count, reply.eval_ns, reply.total_ns) == (
            '{"a": 1}',
            9,
            90,
            180,
        )
        path, body = fake_ollama.requests[0]
        assert path == "/api/chat"
        assert body["format"] == SCHEMA
        assert body["stream"] is False
        assert body["options"] == {"temperature": 0, "seed": 0}
        assert body["messages"] == [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "user text"},
        ]

    @pytest.mark.parametrize(
        ("status", "payload", "code"),
        [
            (500, b"model crashed", "http_500"),
            (404, b'{"error": "model not found"}', "http_404"),
            (200, b"not json", "bad_envelope"),
            (200, b'{"done": true}', "bad_envelope"),
            (200, b'{"message": {"content": 5}}', "bad_envelope"),
            (200, b'["message"]', "bad_envelope"),
        ],
    )
    def test_a_bad_reply_is_a_code_not_a_crash(self, fake_ollama, status, payload, code):
        fake_ollama.script = lambda path, body: (status, {}, payload)
        with pytest.raises(ModelUnavailable) as err:
            OllamaClient(fake_ollama.url).chat("s", "u", SCHEMA)
        assert err.value.code == code

    def test_a_slow_model_times_out(self, slow):
        with pytest.raises(ModelUnavailable) as err:
            OllamaClient(slow.url, timeout=0.2).chat("s", "u", SCHEMA)
        assert err.value.code == "timeout"

    def test_nothing_listening_is_unreachable(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        with pytest.raises(ModelUnavailable) as err:
            OllamaClient(f"http://127.0.0.1:{port}").chat("s", "u", SCHEMA)
        assert err.value.code == "unreachable"

    def test_a_redirect_is_not_followed(self, fake_ollama):
        # A redirect could send the masked note to another host. The client stops at the 307.
        target = "http://127.0.0.2:9/api/chat"
        fake_ollama.script = lambda path, body: (307, {"Location": target}, b"")
        with pytest.raises(ModelUnavailable) as err:
            OllamaClient(fake_ollama.url).chat("s", "u", SCHEMA)
        assert err.value.code == "http_307"
        assert len(fake_ollama.requests) == 1

    def test_proxy_settings_in_the_environment_are_ignored(self, fake_ollama, monkeypatch):
        # A proxy variable would route the loopback call through another host. Pointed at a
        # dead port here: if the client honoured it, the call would fail.
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            dead = f"http://127.0.0.1:{s.getsockname()[1]}"
        for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.setenv(name, dead)
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        fake_ollama.script = lambda path, body: (200, {}, ollama_reply("ok"))
        assert OllamaClient(fake_ollama.url).chat("s", "u", SCHEMA).text == "ok"
        assert len(fake_ollama.requests) == 1


def test_describe_reads_the_digest_and_quantization(fake_ollama):
    import json

    def script(path, body):
        if path == "/api/tags":
            models = [{"name": "other", "digest": "x"}, {"name": "qwen2.5:0.5b", "digest": "abc"}]
            return 200, {}, json.dumps({"models": models}).encode()
        details = {"quantization_level": "Q4_K_M", "parameter_size": "494.03M", "format": "gguf"}
        return 200, {}, json.dumps({"details": details}).encode()

    fake_ollama.script = script
    assert OllamaClient(fake_ollama.url).describe() == {
        "model": "qwen2.5:0.5b",
        "digest": "abc",
        "quantization": "Q4_K_M",
        "parameters": "494.03M",
        "format": "gguf",
    }
