"""The only code that talks to the legacy platform.

The platform's service account can write, and the platform will not stop it (see `legacy.py`), so
this client is where writing is made impossible:

1. **Read actions only.** An action outside `READ_ACTIONS` is refused before an envelope is built,
   so nothing reaches the network.
2. **Escaped input.** Every parameter is XML-escaped, so a value cannot close its element and
   open another. The tools also check each value's shape before it gets here.
3. **Strict parsing.** A response over `MAX_RESPONSE_BYTES`, one with a document type declaration
   (which SOAP 1.1 forbids), one that does not parse, or one whose body is not the answer to the
   action asked is refused, never half-read.
4. **A cap on calls in flight**, so the server never sends the platform more concurrent calls
   than it is assumed to serve, and **bounded retries** of a busy fault or a failed connection,
   within a deadline. Every action here is a read, so a retry cannot apply anything twice.
"""

from __future__ import annotations

import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol
from xml.sax.saxutils import escape

from .legacy import CLM_NS, READ_ACTIONS, SOAP_NS, LegacyClaims, basic_auth

MAX_RESPONSE_BYTES = 1024 * 1024


class LegacyError(Exception):
    """A legacy call did not produce a usable answer. `code` is safe to show and to log."""

    code = "legacy_error"


class ActionNotAllowed(LegacyError):
    code = "action_not_allowed"


class LegacyBusy(LegacyError):
    code = "legacy_busy"


class LegacyUnavailable(LegacyError):
    code = "legacy_unavailable"


class LegacyNotFound(LegacyError):
    code = "not_found"


class LegacyFault(LegacyError):
    code = "legacy_fault"


class InvalidResponse(LegacyError):
    code = "legacy_response_invalid"


class Transport(Protocol):
    def post(self, action: str, body: bytes) -> tuple[int, bytes]: ...


class DirectTransport:
    """Calls the stand-in in process with the same bytes HTTP would carry. Used for the large
    measurements, where tens of thousands of socket round trips would only add time."""

    def __init__(self, legacy: LegacyClaims):
        self.legacy = legacy

    def post(self, action: str, body: bytes) -> tuple[int, bytes]:
        return self.legacy.handle(body, action)


class HttpTransport:
    def __init__(self, url: str, *, timeout: float = 5.0, authorization: str | None = None):
        self.url = url
        self.timeout = timeout
        self.authorization = authorization or basic_auth()

    def post(self, action: str, body: bytes) -> tuple[int, bytes]:
        req = urllib.request.Request(
            self.url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "text/xml; charset=utf-8",
                "SOAPAction": f'"{action}"',
                "Authorization": self.authorization,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, resp.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:  # SOAP 1.1 sends a fault with status 500
            with exc:
                return exc.code, exc.read(MAX_RESPONSE_BYTES + 1)
        except (urllib.error.URLError, OSError) as exc:
            raise LegacyUnavailable() from exc


def request_envelope(action: str, params: dict[str, str]) -> bytes:
    inner = "".join(f"<clm:{k}>{escape(v)}</clm:{k}>" for k, v in params.items())
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<soap:Envelope xmlns:soap="{SOAP_NS}" xmlns:clm="{CLM_NS}">'
        f"<soap:Body><clm:{action}>{inner}</clm:{action}></soap:Body></soap:Envelope>"
    ).encode()


def parse_response(action: str, body: bytes, status: int = 200) -> ET.Element:
    """The answer element of a response, or a `LegacyError` naming why there is none.

    A status other than 200 is expected only with a SOAP fault. Anything else, such as a
    gateway's error page, means the platform was not reached, which is worth a retry.
    """
    if status != 200:
        try:
            parse_response(action, body)
        except (LegacyBusy, LegacyNotFound, LegacyFault):
            raise
        except LegacyError as exc:
            raise LegacyUnavailable() from exc
        raise InvalidResponse()  # an answer with an error status
    if len(body) > MAX_RESPONSE_BYTES:
        raise InvalidResponse()
    if b"<!DOCTYPE" in body or b"<!ENTITY" in body:
        raise InvalidResponse()
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise InvalidResponse() from exc
    if root.tag != f"{{{SOAP_NS}}}Envelope":
        raise InvalidResponse()
    soap_body = root.find(f"{{{SOAP_NS}}}Body")
    if soap_body is None or len(soap_body) != 1:
        raise InvalidResponse()
    answer = soap_body[0]
    if answer.tag == f"{{{SOAP_NS}}}Fault":
        code = (answer.findtext("faultcode") or "").strip().removeprefix("soap:")
        if code == "Server.Busy":
            raise LegacyBusy()
        if code == "Client.NotFound":
            raise LegacyNotFound()
        raise LegacyFault()
    if answer.tag != f"{{{CLM_NS}}}{action}Response":
        raise InvalidResponse()
    return answer


@dataclass
class Stats:
    sent: int = 0
    busy: int = 0
    retries: int = 0
    refused: int = 0
    by_action: dict[str, int] = field(default_factory=dict)


class SoapClient:
    def __init__(
        self,
        transport: Transport,
        *,
        max_in_flight: int = 4,
        retries: int = 2,
        backoff: float = 0.05,
        deadline: float = 5.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.transport = transport
        self.retries = retries
        self.backoff = backoff
        self.deadline = deadline
        self._slots = threading.BoundedSemaphore(max_in_flight)
        self._sleep = sleep
        self._clock = clock
        self._lock = threading.Lock()
        self._local = threading.local()
        self.stats = Stats()

    def sent_by_this_thread(self) -> int:
        """Calls sent by the current thread, so a caller can count its own under concurrency."""
        return getattr(self._local, "sent", 0)

    def _count(self, name: str, action: str | None = None) -> None:
        with self._lock:
            setattr(self.stats, name, getattr(self.stats, name) + 1)
            if action is not None:
                self.stats.by_action[action] = self.stats.by_action.get(action, 0) + 1

    def call(self, action: str, params: dict[str, str]) -> ET.Element:
        if action not in READ_ACTIONS:
            self._count("refused")
            raise ActionNotAllowed()
        body = request_envelope(action, params)
        start = self._clock()
        if not self._slots.acquire(timeout=self.deadline):
            raise LegacyBusy()
        try:
            attempt = 0
            while True:
                try:
                    self._count("sent", action)
                    self._local.sent = self.sent_by_this_thread() + 1
                    status, raw = self.transport.post(action, body)
                    return parse_response(action, raw, status)
                except (LegacyBusy, LegacyUnavailable) as exc:
                    if isinstance(exc, LegacyBusy):
                        self._count("busy")
                    wait = self.backoff * 2**attempt
                    if attempt >= self.retries or self._clock() - start + wait > self.deadline:
                        raise
                    attempt += 1
                    self._count("retries")
                    self._sleep(wait)
        finally:
            self._slots.release()
