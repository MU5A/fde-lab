"""The Model Context Protocol methods, over JSON-RPC 2.0.

Written from the MCP specification, revision 2025-06-18, with the standard library only: no MCP
SDK is installed in this lab and nothing may be downloaded. It implements the parts a tool server
needs and nothing more:

- `initialize` (version negotiation: the client's version if supported, otherwise the latest),
  `ping`, `tools/list` and `tools/call`, and the `notifications/initialized` notification,
- JSON-RPC errors: -32600 for a message that is not a valid request (a batch included, since
  2025-06-18 removed batching), -32601 for an unknown method, -32602 for an unknown tool or
  arguments that do not match the tool's schema,
- a tool that ran and could not answer returns a result with `isError: true` and a code.

The caller's identity is a parameter of `handle`, taken by the transport from a verified token.
No message can set or change it, and a tool sees only the tools its role may use.

Every call is audited: who, which tool, the request id if it passed the argument checks, the
outcome code, and how many legacy calls it made. Never an argument that failed its check, and
never anything the platform returned.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field

from fde_lab.auth.tokens import Identity
from fde_lab.pii.detect import Roster

from .soap import SoapClient
from .tools import InvalidArguments, ToolContext, ToolFailed, check_arguments, run_tool, tools_for

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26")
LATEST = PROTOCOL_VERSIONS[0]
SERVER_INFO = {
    "name": "fde-lab-claims",
    "title": "Acme claims platform (simulated)",
    "version": "0.9.0",
}
INSTRUCTIONS = (
    "Read-only access to pre-authorization requests on Acme's claims platform (simulated), "
    "limited to what the signed-in user may read. Notes have personal identifiers masked."
)

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602


def error(msg_id, code: int, message: str, data: dict | None = None) -> dict:
    err: dict = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": err}


def result(msg_id, value: dict) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": value}


def _valid_id(value: object) -> bool:
    return type(value) is str or type(value) is int


@dataclass
class Audit:
    entries: list[dict] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, **entry) -> None:
        with self._lock:
            self.entries.append(entry)


class McpServer:
    def __init__(self, client: SoapClient, roster: Roster, audit: Audit | None = None):
        self.ctx = ToolContext(client, roster)
        self.audit = audit if audit is not None else Audit()

    def handle(self, message: object, user: Identity) -> dict | None:
        """One JSON-RPC message in; the response, or None for a notification or a response."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return error(None, INVALID_REQUEST, "Invalid request")
        if "method" not in message:
            # A response from the client: this server sends no requests, so there is nothing to
            # match it to.
            return None
        method, msg_id = message["method"], message.get("id")
        if type(method) is not str:
            return error(None, INVALID_REQUEST, "Invalid request")
        if "id" not in message:
            return None  # a notification, such as notifications/initialized
        if not _valid_id(msg_id):
            return error(None, INVALID_REQUEST, "Invalid request")
        params = message.get("params", {})
        if not isinstance(params, dict):
            return error(msg_id, INVALID_PARAMS, "Invalid params")
        if method == "initialize":
            return result(msg_id, self._initialize(params))
        if method == "ping":
            return result(msg_id, {})
        if method == "tools/list":
            return result(msg_id, {"tools": [t.listing() for t in tools_for(user)]})
        if method == "tools/call":
            return self._call(msg_id, params, user)
        return error(msg_id, METHOD_NOT_FOUND, "Method not found")

    def _initialize(self, params: dict) -> dict:
        asked = params.get("protocolVersion")
        return {
            "protocolVersion": asked if asked in PROTOCOL_VERSIONS else LATEST,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": INSTRUCTIONS,
        }

    def _call(self, msg_id, params: dict, user: Identity) -> dict:
        name = params.get("name")
        tool = next((t for t in tools_for(user) if t.name == name), None)
        sent_before = self.ctx.client.sent_by_this_thread()
        if tool is None:
            # The same answer for a tool that does not exist and one the caller's role may not
            # use, and the name is not echoed back.
            self.audit.add(subject=user.subject, role=user.role, tool=None, outcome="unknown_tool")
            return error(msg_id, INVALID_PARAMS, "Unknown tool")
        try:
            args = check_arguments(tool.input_schema, params.get("arguments", {}))
        except InvalidArguments as exc:
            self.audit.add(subject=user.subject, role=user.role, tool=tool.name, outcome=exc.reason)
            return error(msg_id, INVALID_PARAMS, "Invalid arguments", {"reason": exc.reason})
        try:
            out, failed, outcome = run_tool(self.ctx, user, tool, args), False, "ok"
        except ToolFailed as exc:
            out, failed, outcome = {"error": exc.code}, True, exc.code
        self.audit.add(
            subject=user.subject,
            role=user.role,
            tool=tool.name,
            request_id=args.get("request_id"),
            outcome=outcome,
            legacy_calls=self.ctx.client.sent_by_this_thread() - sent_before,
        )
        return result(
            msg_id,
            {
                "content": [{"type": "text", "text": json.dumps(out, sort_keys=True)}],
                "structuredContent": out,
                "isError": failed,
            },
        )
