"""A client for a model served on this machine, and nowhere else.

The client talks to Ollama's `/api/chat` over plain HTTP on a loopback address. It refuses any
other address when it is built, so a configuration mistake cannot send a masked note off the
machine. It also ignores proxy environment variables (`trust_env=False`) and never follows a
redirect: either of those could move a loopback request somewhere else.

Every failure (refused, timed out, not 200, not the expected JSON) becomes `ModelUnavailable` with
a short code. The caller turns that into a case for a person; nothing waits on a model forever.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

DEFAULT_URL = "http://127.0.0.1:11434"
DEFAULT_MODEL = "qwen2.5:0.5b"
# Greedy decoding and a fixed seed, so the same prompt gets the same answer on this machine.
OPTIONS = {"temperature": 0, "seed": 0}


class NotLoopback(ValueError):
    """The model URL is not plain HTTP to a literal loopback address."""


class ModelUnavailable(RuntimeError):
    """The model did not give a usable reply. Carries a code, never the reply text."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Reply:
    text: str
    eval_count: int = 0  # tokens generated
    eval_ns: int = 0  # time spent generating them
    total_ns: int = 0  # time the server spent on the whole call
    prompt_count: int = 0  # tokens read; 0 when the server did not say


def check_loopback(url: str) -> str:
    """Return `url` without a trailing slash if it is `http://<loopback IP>:<port>`.

    Only literal addresses count. A name such as `localhost` is refused, because what it resolves
    to is decided by files and servers this code does not control.
    """
    parts = urlsplit(url)
    if parts.scheme != "http":
        raise NotLoopback("scheme")
    if parts.username is not None or parts.password is not None:
        raise NotLoopback("userinfo")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise NotLoopback("path")
    try:
        address = ipaddress.ip_address(parts.hostname or "")
    except ValueError as exc:
        raise NotLoopback("not_an_ip_address") from exc
    if not address.is_loopback:
        raise NotLoopback("not_loopback")
    try:
        parts.port  # noqa: B018  (raises on a malformed port)
    except ValueError as exc:
        raise NotLoopback("port") from exc
    return url.rstrip("/")


class OllamaClient:
    def __init__(
        self,
        base_url: str = DEFAULT_URL,
        model: str = DEFAULT_MODEL,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ):
        self.base_url = check_loopback(base_url)
        self.model = model
        self._http = httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            trust_env=False,
            follow_redirects=False,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def chat(self, system: str, user: str, schema: dict) -> Reply:
        """One non-streaming chat call whose output is constrained to `schema`."""
        body = {
            "model": self.model,
            "stream": False,
            "format": schema,
            "options": OPTIONS,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        try:
            response = self._http.post("/api/chat", json=body)
        except httpx.TimeoutException as exc:
            raise ModelUnavailable("timeout") from exc
        except httpx.HTTPError as exc:
            raise ModelUnavailable("unreachable") from exc
        if response.status_code != 200:
            raise ModelUnavailable(f"http_{response.status_code}")
        try:
            data = response.json()
            text = data["message"]["content"]
        except (ValueError, KeyError, TypeError) as exc:
            raise ModelUnavailable("bad_envelope") from exc
        if not isinstance(text, str):
            raise ModelUnavailable("bad_envelope")
        return Reply(
            text,
            _int(data.get("eval_count")),
            _int(data.get("eval_duration")),
            _int(data.get("total_duration")),
            _int(data.get("prompt_eval_count")),
        )

    def describe(self) -> dict:
        """The served model's name, digest and quantization, for the measurement record."""
        try:
            tags = self._http.get("/api/tags").json()
            show = self._http.post("/api/show", json={"model": self.model}).json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ModelUnavailable("unreachable") from exc
        digest = next((m["digest"] for m in tags.get("models", []) if m["name"] == self.model), "")
        details = show.get("details", {})
        return {
            "model": self.model,
            "digest": digest,
            "quantization": details.get("quantization_level", ""),
            "parameters": details.get("parameter_size", ""),
            "format": details.get("format", ""),
        }


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0
