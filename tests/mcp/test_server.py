"""The protocol: JSON-RPC 2.0 framing and the MCP methods, as revision 2025-06-18 describes them."""

from __future__ import annotations

import json

import pytest

from fde_lab.mcp.server import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    LATEST,
    METHOD_NOT_FOUND,
    PROTOCOL_VERSIONS,
)


def rpc(method: str, params=None, msg_id=1) -> dict:
    message = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


class TestInitialize:
    @pytest.mark.parametrize("version", PROTOCOL_VERSIONS)
    def test_a_supported_version_is_echoed(self, server, caller, version):
        out = server.handle(rpc("initialize", {"protocolVersion": version}), caller("reviewer"))
        assert out["result"]["protocolVersion"] == version

    @pytest.mark.parametrize("version", ["2024-11-05", "2099-01-01", None, 5])
    def test_otherwise_the_latest(self, server, caller, version):
        out = server.handle(rpc("initialize", {"protocolVersion": version}), caller("reviewer"))
        assert out["result"]["protocolVersion"] == LATEST

    def test_it_offers_tools_and_nothing_else(self, server, caller):
        out = server.handle(rpc("initialize", {"protocolVersion": LATEST}), caller("reviewer"))
        assert out["result"]["capabilities"] == {"tools": {"listChanged": False}}
        assert out["result"]["serverInfo"]["name"] == "fde-lab-claims"
        assert "simulated" in out["result"]["serverInfo"]["title"]


class TestFraming:
    def test_ping(self, server, caller):
        assert server.handle(rpc("ping", msg_id="a"), caller("reviewer")) == {
            "jsonrpc": "2.0",
            "id": "a",
            "result": {},
        }

    def test_a_notification_gets_no_answer(self, server, caller):
        message = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        assert server.handle(message, caller("reviewer")) is None

    def test_a_notification_runs_no_tool(self, server, caller, legacy):
        message = {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": "get_preauth_request", "arguments": {"request_id": "SYN-R-000001"}},
        }
        assert server.handle(message, caller("medical_director")) is None
        assert legacy.calls == []

    def test_a_response_from_the_client_is_ignored(self, server, caller):
        assert server.handle({"jsonrpc": "2.0", "id": 1, "result": {}}, caller("reviewer")) is None

    @pytest.mark.parametrize(
        "message",
        [
            [rpc("ping"), rpc("ping")],  # batches were removed in 2025-06-18
            "ping",
            None,
            {"id": 1, "method": "ping"},
            {"jsonrpc": "1.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "id": 1, "method": 5},
            {"jsonrpc": "2.0", "id": None, "method": "ping"},
            {"jsonrpc": "2.0", "id": True, "method": "ping"},
            {"jsonrpc": "2.0", "id": 1.5, "method": "ping"},
            {"jsonrpc": "2.0", "id": {"a": 1}, "method": "ping"},
        ],
    )
    def test_invalid_requests(self, server, caller, message):
        out = server.handle(message, caller("reviewer"))
        assert out["error"]["code"] == INVALID_REQUEST and out["id"] is None

    def test_an_unknown_method(self, server, caller):
        out = server.handle(rpc("resources/list"), caller("reviewer"))
        assert out["error"]["code"] == METHOD_NOT_FOUND and out["id"] == 1

    def test_params_must_be_an_object(self, server, caller):
        out = server.handle(rpc("tools/list", ["x"]), caller("reviewer"))
        assert out["error"]["code"] == INVALID_PARAMS

    def test_every_reply_is_json(self, server, caller):
        out = server.handle(
            rpc("tools/call", {"name": "list_open_requests", "arguments": {"limit": 3}}),
            caller("medical_director"),
        )
        assert json.loads(json.dumps(out)) == out


class TestTools:
    def test_listing(self, server, caller):
        out = server.handle(rpc("tools/list"), caller("reviewer"))
        tools = out["result"]["tools"]
        assert [t["name"] for t in tools] == [
            "get_preauth_request",
            "check_member_coverage",
            "list_open_requests",
        ]
        for tool in tools:
            assert set(tool) == {"name", "description", "inputSchema"}
            assert "Read only" in tool["description"]

    def test_the_text_content_is_the_structured_content(self, server, caller):
        out = server.handle(
            rpc(
                "tools/call",
                {"name": "get_preauth_request", "arguments": {"request_id": "SYN-R-000001"}},
            ),
            caller("medical_director"),
        )["result"]
        assert out["isError"] is False
        assert out["content"][0]["type"] == "text"
        assert json.loads(out["content"][0]["text"]) == out["structuredContent"]

    def test_an_unknown_tool_name_is_not_echoed(self, server, caller):
        out = server.handle(
            rpc("tools/call", {"name": "<script>alert(1)</script>"}), caller("reviewer")
        )
        assert out["error"] == {"code": INVALID_PARAMS, "message": "Unknown tool"}
        assert "script" not in json.dumps(out)

    @pytest.mark.parametrize("name", [None, 5, ["get_preauth_request"]])
    def test_a_name_that_is_not_a_string(self, server, caller, name):
        out = server.handle(rpc("tools/call", {"name": name}), caller("reviewer"))
        assert out["error"]["message"] == "Unknown tool"


class TestAudit:
    def test_each_call_is_audited_with_its_outcome_and_legacy_calls(
        self, server, caller, request_in
    ):
        reviewer = caller("reviewer", "north")
        for rid in (request_in("north"), request_in("coast")):
            server.handle(
                rpc(
                    "tools/call",
                    {"name": "check_member_coverage", "arguments": {"request_id": rid}},
                ),
                reviewer,
            )
        first, second = server.audit.entries
        assert first == {
            "subject": reviewer.subject,
            "role": "reviewer",
            "tool": "check_member_coverage",
            "request_id": request_in("north"),
            "outcome": "ok",
            "legacy_calls": 2,
        }
        assert second["outcome"] == "not_found" and second["legacy_calls"] == 1

    def test_the_audit_holds_no_platform_data(self, server, caller, dataset, members):
        director = caller("medical_director")
        for request in dataset["requests"][:50]:
            server.handle(
                rpc(
                    "tools/call",
                    {
                        "name": "get_preauth_request",
                        "arguments": {"request_id": request["request_id"]},
                    },
                ),
                director,
            )
        logged = json.dumps(server.audit.entries)
        for request in dataset["requests"][:50]:
            member = members[request["member_id"]]
            for value in (member["member_id"], member["ssn"], member["name"], request["note"][:30]):
                assert value not in logged

    def test_a_rejected_argument_is_not_logged(self, server, caller):
        server.handle(
            rpc(
                "tools/call",
                {"name": "get_preauth_request", "arguments": {"request_id": "x\nFORGED LINE"}},
            ),
            caller("reviewer"),
        )
        assert "FORGED" not in json.dumps(server.audit.entries)
        assert server.audit.entries[0]["outcome"] == "bad_format"

    def test_a_hidden_tool_name_is_not_logged(self, server, caller):
        server.handle(rpc("tools/call", {"name": "get_preauth_request"}), caller("admin"))
        assert server.audit.entries == [
            {
                "subject": caller("admin").subject,
                "role": "admin",
                "tool": None,
                "outcome": "unknown_tool",
            }
        ]
