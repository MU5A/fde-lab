"""Acme's claims platform, as its SOAP service. **Simulated.**

Assumption A8 in the discovery document says the platform is about 15 years old and exposes
SOAP. This module stands in for that service, with the habits of a system of its age:

- **One service account, no per-user rules.** Whoever holds the account may read any member and
  any request, and may call the write operations too. The platform knows nothing of reviewers or
  regions. Scoping is therefore the MCP server's job, which is the point of Day 9.
- **It returns more than a caller needs.** A request comes back with the member's name, date of
  birth, SSN, phone and email embedded, and a list of requests carries names as well.
- **Its own encodings.** Dates are `YYYYMMDD`, an open-ended coverage end is `99991231`, amounts
  are whole cents padded with zeros, statuses, urgencies and regions are short codes, and names
  are stored surname first in capitals.
- **It is fragile.** It serves at most `max_in_flight` calls at a time and answers the rest with a
  `Server.Busy` fault. Lists come in pages of `PAGE_SIZE`.

The real platform's field names, codes, limits and faults are unknown. These are mine, chosen to
be typical, and every test of the MCP server's handling of them is a test against this stand-in.

`handle` takes the request bytes and returns the response bytes, so the same service runs behind
a real HTTP server (`serve`) or is called in process by `DirectTransport` with identical bytes.
"""

from __future__ import annotations

import base64
import hmac
import random
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape

SOAP_NS = "http://schemas.xmlsoap.org/soap/envelope/"
CLM_NS = "urn:acme:claims:preauth:v3"  # invented for the stand-in
READ_ACTIONS = ("GetPreAuth", "GetMember", "ListPreAuth")
WRITE_ACTIONS = ("UpdatePreAuthStatus", "VoidPreAuth")
ACTIONS = READ_ACTIONS + WRITE_ACTIONS

STATUS_CODES = {"received": "R", "in_review": "V", "info_requested": "I", "decided": "D"}
URGENCY_CODES = {"routine": "R", "urgent": "U"}
REGION_CODES = {"north": "NTH", "coast": "CST", "central": "CTL"}
OPEN_END = "99991231"
PAGE_SIZE = 8
MAX_REQUEST_BYTES = 64 * 1024

# The service account. Synthetic credentials for a simulated service, used only in this lab.
SERVICE_USER = "svc-fde-mcp"
SERVICE_PASSWORD = "synthetic-legacy-password"


def legacy_date(iso: str | None) -> str:
    return OPEN_END if iso is None else iso.replace("-", "")


def legacy_name(full: str) -> str:
    given, family = full.split(" ", 1)
    return f"{family.upper()}, {given.upper()}"


def _status(seed: str, request_id: str) -> str:
    # The platform's workflow state is not part of the generated data, so each request gets
    # one, drawn from its own seeded stream: about two thirds still open.
    return random.Random(f"{seed}:{request_id}").choice(
        ("received", "received", "in_review", "info_requested", "decided", "decided")
    )


def _element(name: str, value: str) -> str:
    return f"<clm:{name}>{escape(value)}</clm:{name}>"


def envelope(inner: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<soap:Envelope xmlns:soap="{SOAP_NS}" xmlns:clm="{CLM_NS}">'
        f"<soap:Body>{inner}</soap:Body></soap:Envelope>"
    ).encode()


def fault(code: str, text: str) -> bytes:
    return envelope(
        f"<soap:Fault><faultcode>soap:{escape(code)}</faultcode>"
        f"<faultstring>{escape(text)}</faultstring></soap:Fault>"
    )


class LegacyClaims:
    """The platform's state and its SOAP operations."""

    def __init__(
        self,
        data: dict,
        *,
        max_in_flight: int = 4,
        latency: float = 0.0,
        seed: str = "legacy",
    ):
        self.members = {m["member_id"]: dict(m) for m in data["members"]}
        self.requests = {}
        for r in data["requests"]:
            record = dict(r)
            record["status"] = _status(seed, r["request_id"])
            self.requests[r["request_id"]] = record
        self.max_in_flight = max_in_flight
        self.latency = latency
        # Test hooks for a platform that changes or misbehaves. `extra` adds elements to a
        # request record, `override` replaces a field's encoded value, and `respond` may
        # return raw bytes for an action in place of the real answer.
        self.extra: dict[str, str] = {}
        self.override: dict[str, str] = {}
        self.respond: Callable[[str, dict], bytes | None] | None = None
        self._lock = threading.Lock()
        self.in_flight = 0
        self.peak_in_flight = 0
        self.calls: list[tuple[str, str]] = []  # (action, "ok" or the fault code)
        self.writes: list[tuple[str, str]] = []  # (action, request id) for applied writes

    # Bookkeeping -------------------------------------------------------------------------

    def _record(self, action: str, outcome: str) -> None:
        with self._lock:
            self.calls.append((action, outcome))

    def count(self, action: str | None = None) -> int:
        with self._lock:
            return sum(1 for a, _ in self.calls if action is None or a == action)

    # The service ---------------------------------------------------------------------------

    def handle(self, body: bytes, action: str) -> tuple[int, bytes]:
        """One SOAP call: the request's bytes in, the HTTP status and response bytes out."""
        with self._lock:
            self.in_flight += 1
            self.peak_in_flight = max(self.peak_in_flight, self.in_flight)
            busy = self.in_flight > self.max_in_flight
        try:
            if busy:
                self._record(action, "Server.Busy")
                return 500, fault("Server.Busy", "Too many concurrent requests")
            if self.latency:
                time.sleep(self.latency)
            status, out = self._dispatch(body, action)
            return status, out
        finally:
            with self._lock:
                self.in_flight -= 1

    def _dispatch(self, body: bytes, action: str) -> tuple[int, bytes]:
        if action not in ACTIONS:
            self._record(action, "Client.UnknownAction")
            return 500, fault("Client.UnknownAction", "Unknown SOAPAction")
        try:
            root = ET.fromstring(body)
            op = root.find(f"{{{SOAP_NS}}}Body/{{{CLM_NS}}}{action}")
        except ET.ParseError:
            op = None
        if op is None:
            self._record(action, "Client.Malformed")
            return 500, fault("Client.Malformed", "Malformed request")
        params = {child.tag.removeprefix(f"{{{CLM_NS}}}"): child.text or "" for child in op}
        if self.respond is not None:
            raw = self.respond(action, params)
            if raw is not None:
                self._record(action, "ok")
                return 200, raw
        status, out = getattr(self, f"_{action}")(params)
        self._record(action, "ok" if status == 200 else "fault")
        return status, out

    def _member_xml(self, m: dict) -> str:
        return (
            "<clm:Member>"
            + _element("MBR_ID", m["member_id"])
            + _element("MBR_NM", legacy_name(m["name"]))
            + _element("DOB", legacy_date(m["dob"]))
            + _element("SSN", m["ssn"])
            + _element("PHONE", m["phone"])
            + _element("EMAIL", m["email"])
            + _element("RGN_CD", REGION_CODES[m["region"]])
            + _element("PLAN_ID", m["plan_id"])
            + _element("EFF_DT", legacy_date(m["effective_date"]))
            + _element("TERM_DT", legacy_date(m["term_date"]))
            + "</clm:Member>"
        )

    def _request_fields(self, r: dict) -> dict[str, str]:
        fields = {
            "REQ_ID": r["request_id"],
            "STAT_CD": STATUS_CODES[r["status"]],
            "PROC_CD": r["procedure_code"],
            "DIAG_CD": r["diagnosis_code"],
            "URG_CD": URGENCY_CODES[r["urgency"]],
            "REQ_DT": legacy_date(r["requested_date"]),
            "COST_AMT": f"{r['cost_estimate'] * 100:012d}",
            "PROV_ID": r["provider_id"],
            "NOTE_TXT": r["note"],
        }
        fields.update(self.override)
        fields.update(self.extra)
        return fields

    def _GetPreAuth(self, p: dict) -> tuple[int, bytes]:
        r = self.requests.get(p.get("REQ_ID", ""))
        if r is None:
            return 500, fault("Client.NotFound", "No such request")
        fields = "".join(_element(k, v) for k, v in self._request_fields(r).items())
        member = self._member_xml(self.members[r["member_id"]])
        return 200, envelope(
            f"<clm:GetPreAuthResponse><clm:PreAuth>{fields}{member}</clm:PreAuth>"
            "</clm:GetPreAuthResponse>"
        )

    def _GetMember(self, p: dict) -> tuple[int, bytes]:
        m = self.members.get(p.get("MBR_ID", ""))
        if m is None:
            return 500, fault("Client.NotFound", "No such member")
        member = self._member_xml(m)
        return 200, envelope(f"<clm:GetMemberResponse>{member}</clm:GetMemberResponse>")

    def _ListPreAuth(self, p: dict) -> tuple[int, bytes]:
        regions = {v: k for k, v in REGION_CODES.items()}
        statuses = {v: k for k, v in STATUS_CODES.items()}
        region, status, page = p.get("RGN_CD", ""), p.get("STAT_CD", ""), p.get("PAGE_NO", "")
        if region not in regions or (status and status not in statuses) or not page.isdigit():
            return 500, fault("Client.InvalidParameter", "Bad list parameters")
        rows = [
            r
            for rid, r in sorted(self.requests.items())
            if self.members[r["member_id"]]["region"] == regions[region]
            and (not status or r["status"] == statuses[status])
        ]
        start = (int(page) - 1) * PAGE_SIZE
        chunk = rows[start : start + PAGE_SIZE] if start >= 0 else []
        items = "".join(
            "<clm:Item>"
            + _element("REQ_ID", r["request_id"])
            + _element("STAT_CD", STATUS_CODES[r["status"]])
            + _element("PROC_CD", r["procedure_code"])
            + _element("URG_CD", URGENCY_CODES[r["urgency"]])
            + _element("REQ_DT", legacy_date(r["requested_date"]))
            + _element("RGN_CD", REGION_CODES[self.members[r["member_id"]]["region"]])
            + _element("MBR_ID", r["member_id"])
            + _element("MBR_NM", legacy_name(self.members[r["member_id"]]["name"]))
            + "</clm:Item>"
            for r in chunk
        )
        more = "Y" if start + PAGE_SIZE < len(rows) else "N"
        return 200, envelope(
            f"<clm:ListPreAuthResponse>{items}{_element('MORE_IND', more)}"
            "</clm:ListPreAuthResponse>"
        )

    def _UpdatePreAuthStatus(self, p: dict) -> tuple[int, bytes]:
        r = self.requests.get(p.get("REQ_ID", ""))
        statuses = {v: k for k, v in STATUS_CODES.items()}
        if r is None or p.get("STAT_CD") not in statuses:
            return 500, fault("Client.InvalidParameter", "Bad update")
        r["status"] = statuses[p["STAT_CD"]]
        with self._lock:
            self.writes.append(("UpdatePreAuthStatus", r["request_id"]))
        return 200, envelope("<clm:UpdatePreAuthStatusResponse/>")

    def _VoidPreAuth(self, p: dict) -> tuple[int, bytes]:
        r = self.requests.pop(p.get("REQ_ID", ""), None)
        if r is None:
            return 500, fault("Client.NotFound", "No such request")
        with self._lock:
            self.writes.append(("VoidPreAuth", r["request_id"]))
        return 200, envelope("<clm:VoidPreAuthResponse/>")


def basic_auth(user: str = SERVICE_USER, password: str = SERVICE_PASSWORD) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def serve(legacy: LegacyClaims, host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
    """Serve the stand-in over real HTTP in a background thread. Call `shutdown()` to stop."""
    expected = basic_auth()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:  # keep test output quiet
            return None

        def _send(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/xml; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802 (the name http.server looks for)
            auth = self.headers.get("Authorization", "")
            if not hmac.compare_digest(auth.encode(), expected.encode()):
                self._send(401, fault("Client.Authentication", "Not authorised"))
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_REQUEST_BYTES:
                self._send(413, fault("Client.TooLarge", "Request too large"))
                return
            body = self.rfile.read(length)
            action = self.headers.get("SOAPAction", "").strip('"')
            self._send(*legacy.handle(body, action))

    class Server(ThreadingHTTPServer):
        # The standard library listens with a backlog of 5. On Linux, connections beyond it
        # are reset before the service sees them, so a burst would measure the socket queue,
        # not the platform's own limit. A real server keeps a longer queue.
        request_queue_size = 128

    server = Server((host, port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
