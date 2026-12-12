"""The MCP server over HTTP, with the Day 2 token check on every request."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from fde_lab.auth.tokens import KeyServiceUnavailable, TokenVerifier
from fde_lab.mcp.legacy import LegacyClaims, serve
from fde_lab.mcp.server import McpServer
from fde_lab.mcp.soap import HttpTransport, SoapClient
from fde_lab.mcp.transport import MAX_BODY_BYTES, create_mcp_app
from support import AUDIENCE, ISSUER

NORTH = ["acme-um-reviewers-north"]
DIRECTOR = ["acme-medical-directors"]
ANALYST = ["acme-claims-analysts-north"]
JSON = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture
def http(verifier, server):
    return TestClient(
        create_mcp_app(verifier, server, allowed_origins=["https://assistant.acme.test"])
    )


def call_body(name: str, args: dict, msg_id=1) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": args},
    }


def post(http, token: str | None, body, headers: dict | None = None):
    h = dict(JSON)
    if token is not None:
        h["Authorization"] = f"Bearer {token}"
    h.update(headers or {})
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    return http.post("/mcp", content=data, headers=h)


class TestIdentity:
    def test_the_token_decides_who_is_asking(self, http, mint, request_in):
        rid = request_in("coast")
        north = post(http, mint(NORTH), call_body("get_preauth_request", {"request_id": rid}))
        director = post(http, mint(DIRECTOR), call_body("get_preauth_request", {"request_id": rid}))
        assert north.json()["result"]["structuredContent"] == {"error": "not_found"}
        assert director.json()["result"]["structuredContent"]["region"] == "coast"

    def test_no_token(self, http, legacy):
        r = post(http, None, call_body("list_open_requests", {}))
        assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
        assert legacy.calls == []

    @pytest.mark.parametrize(
        "overrides",
        [
            {"aud": "another-api"},
            {"iss": "http://idp.test/realms/other"},
            {"exp": 1},
        ],
    )
    def test_an_untrusted_token(self, http, mint, legacy, overrides):
        r = post(http, mint(DIRECTOR, **overrides), call_body("list_open_requests", {}))
        assert r.status_code == 401
        assert legacy.calls == []

    def test_a_forged_signature(self, http, mint, attacker_key, legacy):
        r = post(http, mint(DIRECTOR, key=attacker_key), call_body("list_open_requests", {}))
        assert r.status_code == 401 and r.json() == {"error": "bad_signature"}
        assert legacy.calls == []

    def test_a_token_without_a_role(self, http, mint):
        r = post(http, mint(["acme-everyone"]), call_body("list_open_requests", {}))
        assert r.status_code == 403

    def test_the_identity_provider_down(self, server, mint):
        def down(_token):
            raise KeyServiceUnavailable()

        app = create_mcp_app(TokenVerifier(ISSUER, AUDIENCE, down), server)
        r = post(TestClient(app), mint(DIRECTOR), call_body("list_open_requests", {}))
        assert r.status_code == 503

    def test_a_basic_scheme_is_not_a_bearer_token(self, http, mint):
        r = post(
            http,
            None,
            call_body("list_open_requests", {}),
            {"Authorization": f"Basic {mint(DIRECTOR)}"},
        )
        assert r.status_code == 401

    def test_an_analyst_token_sees_no_tools(self, http, mint):
        r = post(http, mint(ANALYST), {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.json()["result"]["tools"] == []


class TestHeaders:
    def test_another_sites_page_is_refused(self, http, mint, legacy):
        r = post(
            http,
            mint(DIRECTOR),
            call_body("list_open_requests", {}),
            {"Origin": "https://evil.example"},
        )
        assert r.status_code == 403 and legacy.calls == []

    def test_an_allowed_origin(self, http, mint):
        r = post(
            http,
            mint(DIRECTOR),
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"Origin": "https://assistant.acme.test"},
        )
        assert r.status_code == 200

    def test_the_origin_is_checked_before_the_token(self, http):
        r = post(http, None, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"Origin": "null"})
        assert r.status_code == 403

    @pytest.mark.parametrize("accept", ["text/event-stream", "text/html"])
    def test_a_client_that_will_not_take_json(self, http, mint, accept):
        r = post(
            http, mint(DIRECTOR), {"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"Accept": accept}
        )
        assert r.status_code == 406

    @pytest.mark.parametrize("accept", ["application/json", "*/*", "application/json; q=0.9"])
    def test_json_is_enough(self, http, mint, accept):
        r = post(
            http, mint(DIRECTOR), {"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"Accept": accept}
        )
        assert r.status_code == 200

    def test_an_unsupported_protocol_version(self, http, mint):
        r = post(
            http,
            mint(DIRECTOR),
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"MCP-Protocol-Version": "2024-11-05"},
        )
        assert r.status_code == 400

    @pytest.mark.parametrize("version", ["2025-06-18", "2025-03-26"])
    def test_supported_protocol_versions(self, http, mint, version):
        r = post(
            http,
            mint(DIRECTOR),
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"MCP-Protocol-Version": version},
        )
        assert r.status_code == 200


class TestBody:
    def test_a_notification_is_accepted_with_no_body(self, http, mint):
        r = post(http, mint(DIRECTOR), {"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert r.status_code == 202 and r.content == b""

    def test_not_json(self, http, mint):
        r = post(http, mint(DIRECTOR), b"{not json")
        assert r.status_code == 400 and r.json()["error"]["code"] == -32700

    def test_not_utf8(self, http, mint):
        r = post(http, mint(DIRECTOR), b"\xff\xfe\x00")
        assert r.status_code == 400

    def test_a_body_over_the_limit(self, http, mint, legacy):
        body = call_body("get_preauth_request", {"request_id": "x" * MAX_BODY_BYTES})
        r = post(http, mint(DIRECTOR), body)
        assert r.status_code == 413 and legacy.calls == []

    def test_get_offers_no_stream(self, http):
        assert http.get("/mcp").status_code == 405

    def test_a_full_session(self, http, mint):
        token = mint(NORTH)
        init = post(
            http,
            token,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
        )
        assert init.json()["result"]["protocolVersion"] == "2025-06-18"
        assert (
            post(http, token, {"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code
            == 202
        )
        listed = post(http, token, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert len(listed.json()["result"]["tools"]) == 3
        rows = post(http, token, call_body("list_open_requests", {"limit": 3}, 3))
        assert {r["region"] for r in rows.json()["result"]["structuredContent"]["requests"]} == {
            "north"
        }


def test_the_platform_over_a_real_socket(dataset, roster):
    legacy = LegacyClaims(dataset)
    server = serve(legacy)
    try:
        url = f"http://127.0.0.1:{server.server_port}/"
        mcp = McpServer(SoapClient(HttpTransport(url)), roster)
        from fde_lab.mcp.evaluate import identity, tool_call

        director = identity(next(u for u in dataset["users"] if u["role"] == "medical_director"))
        reply = tool_call(mcp, director, "check_member_coverage", {"request_id": "SYN-R-000001"})
        assert reply["result"]["isError"] is False
        assert legacy.count() == 2
        wrong = McpServer(
            SoapClient(HttpTransport(url, authorization="Basic d3Jvbmc6d3Jvbmc=")), roster
        )
        reply = tool_call(wrong, director, "get_preauth_request", {"request_id": "SYN-R-000001"})
        assert reply["result"]["structuredContent"] == {"error": "legacy_fault"}
    finally:
        server.shutdown()
        server.server_close()
    dead = McpServer(SoapClient(HttpTransport(url, timeout=0.5), retries=0), roster)
    reply = tool_call(dead, director, "get_preauth_request", {"request_id": "SYN-R-000001"})
    assert reply["result"]["structuredContent"] == {"error": "legacy_unavailable"}


def test_a_gateway_error_over_a_real_socket_is_retried(dataset, roster):
    class Flaky(LegacyClaims):
        failures = 1

        def handle(self, body, action):
            if self.failures:
                self.failures -= 1
                return 502, b"<html>Bad gateway</html>"
            return super().handle(body, action)

    legacy = Flaky(dataset)
    server = serve(legacy)
    try:
        url = f"http://127.0.0.1:{server.server_port}/"
        mcp = McpServer(SoapClient(HttpTransport(url), backoff=0.0), roster)
        from fde_lab.mcp.evaluate import identity, tool_call

        director = identity(next(u for u in dataset["users"] if u["role"] == "medical_director"))
        reply = tool_call(mcp, director, "get_preauth_request", {"request_id": "SYN-R-000001"})
        assert reply["result"]["isError"] is False
        assert mcp.ctx.client.stats.retries == 1
    finally:
        server.shutdown()
        server.server_close()
