"""The MCP server over HTTP: the Streamable HTTP transport of revision 2025-06-18, in its simplest
form. One endpoint, `/mcp`. A POST carries one JSON-RPC message; a request gets one JSON
response, and a notification or a response gets 202 with no body. No event stream is offered, so
GET is 405, which the specification allows. No session ids: every POST stands alone and carries
its own token.

Checks, in order, each before the message is read:

1. **Origin.** A browser page on another site must not reach a server inside the network (DNS
   rebinding), so a request with an `Origin` header not on the allow-list is refused with 403.
2. **Token.** The Day 2 verifier checks signature, issuer, audience and lifetime, and maps groups
   to a role. 401 for a token that cannot be trusted, 403 for one without a usable role, 503 when
   the identity provider's keys cannot be fetched.
3. **Headers.** `Accept` must allow JSON (406 otherwise). An `MCP-Protocol-Version` header naming
   a version this server does not speak is 400.
4. **Body.** At most `MAX_BODY_BYTES` (413), and it must be JSON (400 with a JSON-RPC parse error).
"""

from __future__ import annotations

import json
from collections.abc import Iterable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from fde_lab.auth.tokens import KeyServiceUnavailable, RoleError, TokenError, TokenVerifier

from .server import PARSE_ERROR, PROTOCOL_VERSIONS, McpServer, error

MAX_BODY_BYTES = 64 * 1024


def _refuse(status: int, code: str, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status, headers=headers)


def create_mcp_app(
    verifier: TokenVerifier, server: McpServer, allowed_origins: Iterable[str] = ()
) -> FastAPI:
    app = FastAPI(title="fde-lab MCP server")
    origins = frozenset(allowed_origins)

    @app.get("/mcp")
    def no_stream() -> Response:
        return Response(status_code=405, headers={"Allow": "POST"})

    @app.post("/mcp")
    async def mcp(request: Request) -> Response:
        origin = request.headers.get("origin")
        if origin is not None and origin not in origins:
            return _refuse(403, "origin_not_allowed")

        auth = request.headers.get("authorization", "")
        scheme, _, token = auth.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return _refuse(401, "missing_token", {"WWW-Authenticate": "Bearer"})
        try:
            user = verifier.identity(token)
        except TokenError as exc:
            return _refuse(401, exc.code, {"WWW-Authenticate": "Bearer"})
        except RoleError as exc:
            return _refuse(403, exc.code)
        except KeyServiceUnavailable:
            return _refuse(503, "identity_provider_unavailable")

        accept = request.headers.get("accept", "*/*")
        kinds = {a.split(";")[0].strip() for a in accept.split(",")}
        if not kinds & {"application/json", "application/*", "*/*"}:
            return _refuse(406, "must_accept_json")
        version = request.headers.get("mcp-protocol-version")
        if version is not None and version not in PROTOCOL_VERSIONS:
            return _refuse(400, "unsupported_protocol_version")

        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                return _refuse(413, "body_too_large")
        try:
            message = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return JSONResponse(error(None, PARSE_ERROR, "Parse error"), status_code=400)

        # Tools block on the platform, so they run off the event loop.
        reply = await run_in_threadpool(server.handle, message, user)
        if reply is None:
            return Response(status_code=202)
        return JSONResponse(reply)

    return app
