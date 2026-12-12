"""The simulated platform behaves as the doc says, so the tests against it mean what they claim."""

from __future__ import annotations

import urllib.error
import urllib.request

import pytest

from fde_lab.mcp.legacy import (
    MAX_REQUEST_BYTES,
    PAGE_SIZE,
    LegacyClaims,
    basic_auth,
    legacy_date,
    legacy_name,
    serve,
)
from fde_lab.mcp.naive import NaiveTools
from fde_lab.mcp.soap import DirectTransport, request_envelope


def test_encodings():
    assert legacy_date("2026-07-06") == "20260706"
    assert legacy_date(None) == "99991231"
    assert legacy_name("Ngozi Novak") == "NOVAK, NGOZI"


def test_it_returns_the_members_identifiers(legacy, members):
    """The reason for the allow-lists: the platform hands over everything."""
    answer = NaiveTools(DirectTransport(legacy)).call("GetPreAuth", {"REQ_ID": "SYN-R-000001"})
    member = members[legacy.requests["SYN-R-000001"]["member_id"]]
    assert answer["PreAuth"]["Member"]["SSN"] == member["ssn"]
    assert answer["PreAuth"]["Member"]["MBR_NM"] == legacy_name(member["name"])


def test_it_lets_the_service_account_write(legacy):
    """The reason for the read-only client: the platform does not stop a write."""
    naive = NaiveTools(DirectTransport(legacy))
    naive.call("UpdatePreAuthStatus", {"REQ_ID": "SYN-R-000001", "STAT_CD": "D"})
    naive.call("VoidPreAuth", {"REQ_ID": "SYN-R-000002"})
    assert legacy.requests["SYN-R-000001"]["status"] == "decided"
    assert "SYN-R-000002" not in legacy.requests
    assert legacy.writes == [
        ("UpdatePreAuthStatus", "SYN-R-000001"),
        ("VoidPreAuth", "SYN-R-000002"),
    ]


def test_statuses_are_seeded_and_about_two_thirds_open(dataset):
    a, b = LegacyClaims(dataset), LegacyClaims(dataset)
    assert {k: r["status"] for k, r in a.requests.items()} == {
        k: r["status"] for k, r in b.requests.items()
    }
    open_share = sum(r["status"] != "decided" for r in a.requests.values()) / len(a.requests)
    assert 0.6 < open_share < 0.73


def test_it_refuses_calls_over_its_limit(dataset):
    legacy = LegacyClaims(dataset, max_in_flight=0)
    status, body = legacy.handle(
        request_envelope("GetPreAuth", {"REQ_ID": "SYN-R-000001"}), "GetPreAuth"
    )
    assert status == 500 and b"Server.Busy" in body


def test_lists_come_in_pages(legacy):
    naive = NaiveTools(DirectTransport(legacy))
    page = naive.call("ListPreAuth", {"RGN_CD": "NTH", "PAGE_NO": "1"})
    assert len(page["Item"]) == PAGE_SIZE and page["MORE_IND"] == "Y"
    assert {item["RGN_CD"] for item in page["Item"]} == {"NTH"}
    assert [item["REQ_ID"] for item in page["Item"]] == sorted(i["REQ_ID"] for i in page["Item"])


@pytest.mark.parametrize(
    "params",
    [
        {"RGN_CD": "XXX", "PAGE_NO": "1"},
        {"RGN_CD": "NTH", "PAGE_NO": "one"},
        {"RGN_CD": "NTH", "STAT_CD": "Q", "PAGE_NO": "1"},
    ],
)
def test_bad_list_parameters_are_a_fault(legacy, params):
    assert NaiveTools(DirectTransport(legacy)).call("ListPreAuth", params) == {
        "error": "soap:Client.InvalidParameter"
    }


def test_an_unknown_action_and_a_malformed_body(legacy):
    assert b"Client.UnknownAction" in legacy.handle(b"<x/>", "DropTables")[1]
    assert b"Client.Malformed" in legacy.handle(b"<x", "GetPreAuth")[1]


class TestOverHttp:
    @pytest.fixture
    def url(self, legacy):
        server = serve(legacy)
        yield f"http://127.0.0.1:{server.server_port}/"
        server.shutdown()
        server.server_close()

    def _post(self, url, body: bytes, auth: str | None):
        headers = {"SOAPAction": '"GetPreAuth"', "Content-Type": "text/xml"}
        if auth:
            headers["Authorization"] = auth
        req = urllib.request.Request(url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code

    def test_only_the_service_account(self, url, legacy):
        body = request_envelope("GetPreAuth", {"REQ_ID": "SYN-R-000001"})
        assert self._post(url, body, None) == 401
        assert self._post(url, body, basic_auth("svc-fde-mcp", "guess")) == 401
        assert legacy.calls == []
        assert self._post(url, body, basic_auth()) == 200

    def test_a_request_over_its_limit(self, url, legacy):
        assert self._post(url, b" " * (MAX_REQUEST_BYTES + 1), basic_auth()) == 413
        assert legacy.calls == []
