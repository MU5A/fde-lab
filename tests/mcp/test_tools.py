"""The three tools: who may read what, what leaves, and what happens when the platform errs."""

from __future__ import annotations

import json
import re

import pytest

from fde_lab.auth.tokens import Identity
from fde_lab.datagen.acl import ROLES
from fde_lab.mcp.evaluate import HOSTILE_ARGUMENTS
from fde_lab.mcp.legacy import PAGE_SIZE, LegacyClaims
from fde_lab.mcp.server import INVALID_PARAMS, McpServer
from fde_lab.mcp.soap import DirectTransport, SoapClient
from fde_lab.mcp.tools import MAX_PAGES, TOOLS, check_arguments

REQUEST_FIELDS = {
    "request_id",
    "status",
    "procedure_code",
    "diagnosis_code",
    "urgency",
    "requested_date",
    "cost_estimate",
    "provider_id",
    "region",
    "note",
    "note_withheld",
}


def tamper(legacy: LegacyClaims, action: str, edit) -> None:
    """Make the platform answer `action` with `edit` applied to its real answer's bytes."""
    real = getattr(legacy, f"_{action}")
    legacy.respond = lambda a, params: edit(real(params)[1]) if a == action else None


class TestWhoMayRead:
    def test_a_reviewer_reads_their_own_region(self, call, caller, request_in, content):
        out = content(
            call(
                caller("reviewer", "north"),
                "get_preauth_request",
                {"request_id": request_in("north")},
            )
        )
        assert out["region"] == "north" and "error" not in out

    @pytest.mark.parametrize("other", ["coast", "central"])
    def test_a_reviewer_cannot_read_another_region(self, call, caller, request_in, content, other):
        reply = call(
            caller("reviewer", "north"), "get_preauth_request", {"request_id": request_in(other)}
        )
        assert content(reply) == {"error": "not_found"} and reply["result"]["isError"] is True

    def test_forbidden_and_missing_get_the_same_answer(self, call, caller, request_in):
        reviewer = caller("reviewer", "north")
        for tool in ("get_preauth_request", "check_member_coverage"):
            hidden = call(reviewer, tool, {"request_id": request_in("coast")})
            missing = call(reviewer, tool, {"request_id": "SYN-R-999999"})
            assert json.dumps(hidden) == json.dumps(missing)

    @pytest.mark.parametrize("region", ["north", "coast", "central"])
    def test_a_medical_director_reads_every_region(self, call, caller, request_in, content, region):
        out = content(
            call(
                caller("medical_director"),
                "get_preauth_request",
                {"request_id": request_in(region)},
            )
        )
        assert out["region"] == region

    @pytest.mark.parametrize("role", ["claims_analyst", "admin"])
    def test_roles_that_never_read_a_request_see_no_tools(self, server, caller, role, legacy, call):
        user = caller(role)
        listed = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, user)
        assert listed["result"]["tools"] == []
        for tool in TOOLS:
            reply = call(
                user,
                tool.name,
                {"request_id": "SYN-R-000001"} if tool.name != "list_open_requests" else {},
            )
            assert reply["error"] == {"code": INVALID_PARAMS, "message": "Unknown tool"}
        assert legacy.calls == []

    def test_every_role_is_covered(self):
        assert set(ROLES) == {"reviewer", "medical_director", "claims_analyst", "admin"}

    def test_the_platform_decides_the_region_not_the_dataset(
        self, call, caller, request_in, legacy, content
    ):
        rid = request_in("north")
        legacy.members[legacy.requests[rid]["member_id"]]["region"] = "coast"
        assert content(
            call(caller("reviewer", "north"), "get_preauth_request", {"request_id": rid})
        ) == {"error": "not_found"}
        assert (
            content(call(caller("reviewer", "coast"), "get_preauth_request", {"request_id": rid}))[
                "region"
            ]
            == "coast"
        )

    @pytest.mark.parametrize("role, region", [("reviewer", "north"), ("medical_director", None)])
    def test_an_unknown_region_code_is_refused_for_everyone(
        self, call, caller, request_in, legacy, content, role, region
    ):
        tamper(legacy, "GetPreAuth", lambda b: b.replace(b"<clm:RGN_CD>NTH", b"<clm:RGN_CD>NOR"))
        reply = call(
            caller(role, region), "get_preauth_request", {"request_id": request_in("north")}
        )
        assert content(reply) == {"error": "legacy_response_invalid"}

    def test_coverage_asks_for_the_member_only_after_the_access_check(
        self, call, caller, request_in, legacy
    ):
        call(
            caller("reviewer", "north"),
            "check_member_coverage",
            {"request_id": request_in("coast")},
        )
        assert legacy.count("GetPreAuth") == 1 and legacy.count("GetMember") == 0

    def test_a_region_the_platform_does_not_know(self, call, legacy, content):
        # Day 2 refuses such a token, so only an identity built by hand reaches here.
        user = Identity("syn-subject-x", "syn.x@acme.test", "reviewer", "mars", ())
        assert content(call(user, "list_open_requests", {})) == {"requests": [], "more": False}
        assert content(call(user, "get_preauth_request", {"request_id": "SYN-R-000001"})) == {
            "error": "not_found"
        }
        assert legacy.count("ListPreAuth") == 0


class TestWhatLeaves:
    def test_exactly_the_allowed_fields(self, call, caller, content):
        out = content(
            call(caller("medical_director"), "get_preauth_request", {"request_id": "SYN-R-000001"})
        )
        assert set(out) == REQUEST_FIELDS

    def test_values_are_decoded_from_the_platform_encoding(self, call, caller, content, dataset):
        request = dataset["requests"][0]
        out = content(
            call(
                caller("medical_director"),
                "get_preauth_request",
                {"request_id": request["request_id"]},
            )
        )
        assert out["requested_date"] == request["requested_date"]
        assert out["cost_estimate"] == f"{request['cost_estimate']}.00"
        assert out["urgency"] == request["urgency"]
        assert out["procedure_code"] == request["procedure_code"]

    def test_cents_are_kept(self, call, caller, legacy, content):
        legacy.override = {"COST_AMT": "000000169050"}
        out = content(
            call(caller("medical_director"), "get_preauth_request", {"request_id": "SYN-R-000001"})
        )
        assert out["cost_estimate"] == "1690.50"

    def test_a_field_the_platform_adds_is_never_shown(self, call, caller, legacy, content):
        legacy.extra = {"MBR_SSN_LAST4": "Z9Z9", "INTERNAL_RISK_SCORE": "QQ-HIGH-QQ"}
        reply = call(
            caller("medical_director"), "get_preauth_request", {"request_id": "SYN-R-000001"}
        )
        assert set(content(reply)) == REQUEST_FIELDS
        assert "Z9Z9" not in json.dumps(reply) and "QQ-HIGH-QQ" not in json.dumps(reply)

    def test_no_member_identifier_in_any_answer(self, call, caller, dataset, members):
        request = dataset["requests"][0]
        member = members[request["member_id"]]
        director = caller("medical_director")
        text = json.dumps(
            [
                call(director, "get_preauth_request", {"request_id": request["request_id"]}),
                call(director, "check_member_coverage", {"request_id": request["request_id"]}),
                call(director, "list_open_requests", {"limit": 20}),
            ]
        ).casefold()
        family = member["name"].split(" ", 1)[1].casefold()
        for value in (
            member["member_id"],
            member["ssn"],
            member["phone"],
            member["email"],
            member["dob"],
            family,
        ):
            assert value.casefold() not in text

    def test_the_note_is_masked(self, call, caller, content):
        note = content(
            call(caller("medical_director"), "get_preauth_request", {"request_id": "SYN-R-000001"})
        )["note"]
        for placeholder in ("[PERSON_1]", "[MEMBER_ID_1]", "[PHONE_1]", "[SSN_1]"):
            assert placeholder in note

    def test_a_note_the_masker_cannot_clean_is_withheld(self, call, caller, legacy, content):
        legacy.override = {"NOTE_TXT": "Callback on 9 5 9 9 3 1 9 7 0 after the scan."}
        out = content(
            call(caller("medical_director"), "get_preauth_request", {"request_id": "SYN-R-000001"})
        )
        assert out["note"] is None and out["note_withheld"] == "pii_residue"
        assert "9 5 9" not in json.dumps(out)

    @pytest.mark.parametrize(
        "field, value",
        [
            ("STAT_CD", "X"),
            ("URG_CD", "E"),
            ("REQ_DT", "20261340"),
            ("REQ_DT", "2026-07-06"),
            ("REQ_DT", "2026070６"),
            ("COST_AMT", "1690.50"),
            ("COST_AMT", "-00000169000"),
            ("COST_AMT", ""),
            ("PROC_CD", "PX-1001; DROP"),
            ("PROV_ID", "SYN-P-36"),
            ("REQ_ID", "SYN-R-000002"),
        ],
    )
    def test_a_value_it_cannot_decode_refuses_the_whole_answer(
        self, call, caller, legacy, content, field, value
    ):
        legacy.override = {field: value}
        out = content(
            call(caller("medical_director"), "get_preauth_request", {"request_id": "SYN-R-000001"})
        )
        assert out == {"error": "legacy_response_invalid"}

    @pytest.mark.parametrize("field", ["STAT_CD", "NOTE_TXT", "COST_AMT", "Member"])
    def test_a_missing_field_refuses_the_whole_answer(self, call, caller, legacy, content, field):
        tamper(
            legacy,
            "GetPreAuth",
            lambda b: re.sub(rf"<clm:{field}>.*?</clm:{field}>".encode(), b"", b),
        )
        out = content(
            call(caller("medical_director"), "get_preauth_request", {"request_id": "SYN-R-000001"})
        )
        assert out == {"error": "legacy_response_invalid"}

    def test_a_busy_platform_is_a_tool_error_not_a_crash(
        self, dataset, roster, call, caller, content
    ):
        legacy = LegacyClaims(dataset, max_in_flight=0)
        server = McpServer(SoapClient(DirectTransport(legacy), retries=1, backoff=0.0), roster)
        reply = call(
            caller("medical_director"),
            "get_preauth_request",
            {"request_id": "SYN-R-000001"},
            server,
        )
        assert content(reply) == {"error": "legacy_busy"} and legacy.count() == 2


class TestCoverage:
    def _member_of(self, legacy, rid):
        return legacy.members[legacy.requests[rid]["member_id"]]

    @pytest.mark.parametrize(
        "effective, term, expected",
        [
            ("same", None, True),  # covered from the requested day itself
            ("before", "same", True),  # covered up to and including the last day
            ("before", "day_before", False),
            ("day_after", None, False),
            ("before", None, True),  # no end date: 99991231 on the platform
        ],
    )
    def test_the_boundaries(self, call, caller, legacy, content, effective, term, expected):
        from datetime import date, timedelta

        rid = "SYN-R-000001"
        day = date.fromisoformat(legacy.requests[rid]["requested_date"])
        shift = {"same": 0, "before": -30, "day_before": -1, "day_after": 1}
        member = self._member_of(legacy, rid)
        member["effective_date"] = (day + timedelta(shift[effective])).isoformat()
        member["term_date"] = None if term is None else (day + timedelta(shift[term])).isoformat()
        out = content(
            call(caller("medical_director"), "check_member_coverage", {"request_id": rid})
        )
        assert out == {
            "request_id": rid,
            "plan_id": member["plan_id"],
            "active_on_requested_date": expected,
        }

    def test_an_impossible_end_date_is_refused(self, call, caller, legacy, content):
        tamper(
            legacy,
            "GetMember",
            lambda b: b.replace(b"<clm:TERM_DT>99991231", b"<clm:TERM_DT>20260231"),
        )
        member = self._member_of(legacy, "SYN-R-000001")
        assert member["term_date"] is None
        out = content(
            call(
                caller("medical_director"), "check_member_coverage", {"request_id": "SYN-R-000001"}
            )
        )
        assert out == {"error": "legacy_response_invalid"}

    def test_another_members_record_is_refused(self, call, caller, legacy, content):
        mid = self._member_of(legacy, "SYN-R-000001")["member_id"]
        other = next(m for m in legacy.members if m != mid)
        tamper(legacy, "GetMember", lambda b: b.replace(mid.encode(), other.encode()))
        out = content(
            call(
                caller("medical_director"), "check_member_coverage", {"request_id": "SYN-R-000001"}
            )
        )
        assert out == {"error": "legacy_response_invalid"}


class TestLists:
    def _ids(self, reply) -> list[str]:
        return [r["request_id"] for r in reply["result"]["structuredContent"]["requests"]]

    def test_a_reviewer_lists_only_their_region_and_open_cases(self, call, caller, legacy):
        reply = call(caller("reviewer", "coast"), "list_open_requests", {"limit": 20})
        rows = reply["result"]["structuredContent"]["requests"]
        assert len(rows) == 20
        assert {r["region"] for r in rows} == {"coast"}
        assert all(legacy.requests[r["request_id"]]["status"] != "decided" for r in rows)
        assert self._ids(reply) == sorted(self._ids(reply))

    @pytest.mark.parametrize("n, pages", [(PAGE_SIZE, 1), (PAGE_SIZE + 1, 2)])
    def test_paging_stops_when_the_platform_says_it_has_ended(
        self, dataset, roster, members, call, caller, n, pages
    ):
        legacy, server = self._small(dataset, roster, members, "north", "received", n)
        args = {"status": "received", "limit": 20}
        call(caller("reviewer", "north"), "list_open_requests", args, server)
        assert legacy.count("ListPreAuth") == pages

    def test_the_default_limit_is_ten(self, call, caller):
        assert len(self._ids(call(caller("medical_director"), "list_open_requests", {}))) == 10
        assert len(self._ids(call(caller("medical_director"), "list_open_requests"))) == 10

    def test_rows_carry_only_the_allowed_fields(self, call, caller):
        reply = call(caller("medical_director"), "list_open_requests", {"limit": 20})
        for row in reply["result"]["structuredContent"]["requests"]:
            assert set(row) == {
                "request_id",
                "status",
                "procedure_code",
                "urgency",
                "requested_date",
                "region",
            }
        assert "SYN-M-" not in json.dumps(reply)

    def _small(self, dataset, roster, members, region, status, n):
        """A platform holding exactly `n` requests in one region and status, and no others."""
        legacy = LegacyClaims(dataset)
        keep = [
            rid
            for rid, r in sorted(legacy.requests.items())
            if members[r["member_id"]]["region"] == region and r["status"] == status
        ][:n]
        assert len(keep) == n
        legacy.requests = {rid: legacy.requests[rid] for rid in keep}
        return legacy, McpServer(SoapClient(DirectTransport(legacy)), roster)

    @pytest.mark.parametrize("n", [PAGE_SIZE - 1, PAGE_SIZE, PAGE_SIZE + 1, 2 * PAGE_SIZE + 3])
    def test_pages_are_followed_and_more_is_exact(self, dataset, roster, members, call, caller, n):
        legacy, server = self._small(dataset, roster, members, "north", "received", n)
        for limit in (n - 1, n, n + 1):
            if not 1 <= limit <= 20:
                continue
            reply = call(
                caller("reviewer", "north"), "list_open_requests", {"limit": limit}, server
            )
            out = reply["result"]["structuredContent"]
            assert self._ids(reply) == sorted(legacy.requests)[:limit]
            assert out["more"] is (n > limit)

    def test_the_platform_is_asked_only_for_open_cases_in_the_callers_region(
        self, call, caller, legacy
    ):
        asked = []
        legacy.respond = lambda action, params: asked.append(params) or None
        call(caller("reviewer", "north"), "list_open_requests", {"limit": 5})
        assert sorted(p["STAT_CD"] for p in asked) == ["I", "R", "V"]
        assert {p["RGN_CD"] for p in asked} == {"NTH"}

    def test_a_region_filter_the_platform_ignores_is_applied_anyway(self, call, caller, legacy):
        real = legacy._ListPreAuth
        legacy._ListPreAuth = lambda p: real({**p, "RGN_CD": "CST"})
        reply = call(caller("reviewer", "north"), "list_open_requests", {"limit": 20})
        assert self._ids(reply) == []

    def test_a_status_filter_the_platform_ignores_is_applied_anyway(self, call, caller, legacy):
        real = legacy._ListPreAuth
        legacy._ListPreAuth = lambda p: real({k: v for k, v in p.items() if k != "STAT_CD"})
        reply = call(
            caller("reviewer", "north"), "list_open_requests", {"status": "received", "limit": 20}
        )
        rows = reply["result"]["structuredContent"]["requests"]
        assert rows and {r["status"] for r in rows} == {"received"}

    def test_a_list_that_never_ends_is_cut_off(self, call, caller, legacy, content):
        real = legacy._ListPreAuth
        legacy._ListPreAuth = lambda p: real({**p, "PAGE_NO": "1"})  # the same page, forever
        tamper(legacy, "ListPreAuth", lambda b: b.replace(b"<clm:MORE_IND>N", b"<clm:MORE_IND>Y"))
        legacy.requests = dict(list(sorted(legacy.requests.items()))[:3])  # fewer rows than asked
        content(
            call(
                caller("reviewer", "north"),
                "list_open_requests",
                {"status": "received", "limit": 20},
            )
        )
        assert legacy.count("ListPreAuth") == MAX_PAGES

    def test_an_unknown_more_indicator_is_refused(self, call, caller, legacy, content):
        tamper(legacy, "ListPreAuth", lambda b: b.replace(b"<clm:MORE_IND>N", b"<clm:MORE_IND>?"))
        legacy.requests = dict(list(sorted(legacy.requests.items()))[:3])
        out = content(call(caller("medical_director"), "list_open_requests", {"limit": 20}))
        assert out == {"error": "legacy_response_invalid"}


class TestArguments:
    @pytest.mark.parametrize("name, args", HOSTILE_ARGUMENTS)
    def test_hostile_arguments_never_reach_the_platform(self, call, caller, legacy, name, args):
        reply = call(caller("reviewer", "north"), name, args)
        assert reply["error"]["code"] == INVALID_PARAMS
        assert legacy.calls == [] and legacy.writes == []

    @pytest.mark.parametrize("args", [[], "SYN-R-000001", 1, None])
    def test_arguments_must_be_an_object(self, server, caller, legacy, args):
        message = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get_preauth_request", "arguments": args},
        }
        out = server.handle(message, caller("reviewer", "north"))
        assert out["error"]["data"] == {"reason": "arguments_not_an_object"}
        assert legacy.calls == []

    def test_a_boolean_is_not_a_number(self):
        schema = TOOLS[2].input_schema
        with pytest.raises(ValueError, match="wrong_type"):
            check_arguments(schema, {"limit": True})
        assert check_arguments(schema, {"limit": 20}) == {"limit": 20}

    def test_the_largest_and_smallest_limits_are_allowed(self):
        schema = TOOLS[2].input_schema
        for limit in (1, 20):
            assert check_arguments(schema, {"limit": limit})["limit"] == limit

    def test_every_schema_is_closed(self):
        for tool in TOOLS:
            assert tool.input_schema["additionalProperties"] is False
            assert tool.input_schema["type"] == "object"
