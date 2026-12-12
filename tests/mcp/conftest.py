"""Fixtures for the MCP server tests: the simulated platform, a server over it, and callers."""

from __future__ import annotations

import pytest

from fde_lab.auth.tokens import Identity
from fde_lab.mcp.evaluate import identity
from fde_lab.mcp.legacy import LegacyClaims
from fde_lab.mcp.server import McpServer
from fde_lab.mcp.soap import DirectTransport, SoapClient
from fde_lab.pii.detect import Roster
from support import (  # noqa: F401  (fixtures are registered by importing them)
    AUDIENCE,
    ISSUER,
    attacker_key,
    bearer,
    mint,
    signing_key,
    verifier,
)


@pytest.fixture(scope="session")
def roster(dataset) -> Roster:
    return Roster.from_dataset(dataset["members"], dataset["users"])


@pytest.fixture
def legacy(dataset) -> LegacyClaims:
    return LegacyClaims(dataset)


@pytest.fixture
def client(legacy) -> SoapClient:
    return SoapClient(DirectTransport(legacy))


@pytest.fixture
def server(client, roster) -> McpServer:
    return McpServer(client, roster)


@pytest.fixture(scope="session")
def members(dataset) -> dict[str, dict]:
    return {m["member_id"]: m for m in dataset["members"]}


@pytest.fixture(scope="session")
def caller(dataset):
    """The first user in the dataset with a role and region, as a verified identity would be."""

    def _caller(role: str, region: str | None = None) -> Identity:
        user = next(
            u
            for u in dataset["users"]
            if u["role"] == role and (region is None or u["region"] == region)
        )
        return identity(user)

    return _caller


@pytest.fixture(scope="session")
def request_in(dataset, members):
    """A request id whose member lives in the given region."""

    def _request_in(region: str, nth: int = 0) -> str:
        ids = [
            r["request_id"]
            for r in dataset["requests"]
            if members[r["member_id"]]["region"] == region
        ]
        return ids[nth]

    return _request_in


@pytest.fixture
def call(server):
    def _call(user: Identity, name: str, args: dict | None = None, srv: McpServer | None = None):
        message = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": name}}
        if args is not None:
            message["params"]["arguments"] = args
        return (srv or server).handle(message, user)

    return _call


@pytest.fixture(scope="session")
def content():
    """The structured answer of a tool call that ran (successfully or not)."""

    def _content(reply: dict) -> dict:
        assert "result" in reply, reply
        return reply["result"]["structuredContent"]

    return _content
