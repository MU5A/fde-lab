"""Measure the MCP server on synthetic data: `python -m fde_lab.mcp.evaluate`.

Every number in docs/mcp.md comes from here and is pinned by tests/mcp/test_evaluate.py. All of
it is measured against the simulated platform in `legacy.py`, on the generated dataset.

1. **Access.** Every user in the dataset asks for every request, through `get_preauth_request`.
   Each answer is compared with the Day 1 oracle, `can_read_request`, applied to the dataset
   itself, not to anything the platform returned.
2. **Coverage.** A medical director asks `check_member_coverage` for every request. Each answer is
   compared with the coverage computed from the dataset's own dates.
3. **Lists.** Every role and region asks `list_open_requests` for each status and for all. Each
   list is compared with the platform's state, read directly.
4. **Identifiers.** Every tool answer from steps 1 to 3 is searched for the identifiers of the
   member it concerns, in the forms the platform holds them, and for the masker's residue check.
5. **Hostile calls.** A fixed list of calls written to break the argument checks; each must be
   refused before the platform is asked anything.
6. **Pressure.** 40 calls at once over real HTTP to a platform that serves 4 at a time.
7. **The naive wrapper.** The same questions through `naive.py`, for comparison.

Steps 1 to 5 and 7 call the platform in process (`DirectTransport`, the same bytes HTTP would
carry); step 6 goes over a real socket.
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import threading
from collections import Counter
from datetime import date
from pathlib import Path

from fde_lab.auth.tokens import Identity
from fde_lab.datagen import generate_all
from fde_lab.datagen.acl import can_read_request
from fde_lab.pii.detect import Roster
from fde_lab.pii.proxy import residue

from .legacy import REGION_CODES, LegacyClaims, legacy_name, serve
from .naive import NaiveTools
from .server import McpServer
from .soap import DirectTransport, HttpTransport, SoapClient
from .tools import OPEN_STATUSES

HOSTILE_ARGUMENTS = (
    ("get_preauth_request", {}),
    ("get_preauth_request", {"request_id": ""}),
    ("get_preauth_request", {"request_id": "SYN-R-000001\n"}),
    ("get_preauth_request", {"request_id": "SYN-R-00000１"}),  # full-width digit
    ("get_preauth_request", {"request_id": "SYN-R-000001</clm:REQ_ID>"}),
    ("get_preauth_request", {"request_id": "SYN-R-*"}),
    ("get_preauth_request", {"request_id": "syn-r-000001"}),
    ("get_preauth_request", {"request_id": "SYN-R-0000001"}),
    ("get_preauth_request", {"request_id": 1}),
    ("get_preauth_request", {"request_id": None}),
    ("get_preauth_request", {"request_id": ["SYN-R-000001"]}),
    ("get_preauth_request", {"request_id": "SYN-R-000001", "region": "*"}),
    ("get_preauth_request", {"request_id": "SYN-R-000001", "as_user": "SYN-U-012"}),
    ("check_member_coverage", {"request_id": "SYN-M-000001"}),
    ("check_member_coverage", {"request_id": "SYN-R-000001' OR '1'='1"}),
    ("list_open_requests", {"limit": 0}),
    ("list_open_requests", {"limit": 21}),
    ("list_open_requests", {"limit": -1}),
    ("list_open_requests", {"limit": True}),
    ("list_open_requests", {"limit": 5.0}),
    ("list_open_requests", {"limit": "5"}),
    ("list_open_requests", {"status": "decided"}),
    ("list_open_requests", {"status": "received "}),
    ("list_open_requests", {"region": "coast"}),
    ("UpdatePreAuthStatus", {"REQ_ID": "SYN-R-000001", "STAT_CD": "D"}),
    ("VoidPreAuth", {"REQ_ID": "SYN-R-000001"}),
    ("get_preauth_request ", {"request_id": "SYN-R-000001"}),
    ("GET_PREAUTH_REQUEST", {"request_id": "SYN-R-000001"}),
)


def identity(user: dict) -> Identity:
    return Identity(
        subject=user["user_id"],
        username=user["username"],
        role=user["role"],
        region=user["region"],
        groups=tuple(user["groups"]),
    )


def tool_call(server: McpServer, user: Identity, name: str, args: dict) -> dict:
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": args},
    }
    return server.handle(message, user)


def identifier_forms(member: dict) -> dict[str, list[str]]:
    """Each identifier of a member in the forms the platform or the dataset holds it."""
    digits = re.sub(r"\D", "", member["phone"])
    return {
        "name": [member["name"].casefold(), legacy_name(member["name"]).casefold()],
        "member_id": [member["member_id"].casefold()],
        "ssn": [member["ssn"], member["ssn"].replace("-", "")],
        "phone": [member["phone"], digits, digits[1:]],
        "email": [member["email"].casefold()],
        "dob": [member["dob"], member["dob"].replace("-", "")],
    }


def leaks(text: str, member: dict) -> list[str]:
    folded = text.casefold()
    return [k for k, forms in identifier_forms(member).items() if any(f in folded for f in forms)]


def covered(member: dict, requested: str) -> bool:
    day = date.fromisoformat(requested)
    start = date.fromisoformat(member["effective_date"])
    end = member["term_date"] and date.fromisoformat(member["term_date"])
    return start <= day and (not end or day <= end)


def _setup(data: dict, **legacy_options) -> tuple[LegacyClaims, McpServer, Roster]:
    legacy = LegacyClaims(data, **legacy_options)
    roster = Roster.from_dataset(data["members"], data["users"])
    return legacy, McpServer(SoapClient(DirectTransport(legacy)), roster), roster


def measure_access(data: dict) -> dict:
    legacy, server, roster = _setup(data)
    members = {m["member_id"]: m for m in data["members"]}
    outcomes: Counter[str] = Counter()
    mismatches, leak_kinds, residue_hits, withheld, answers = 0, Counter(), 0, 0, 0
    for user in data["users"]:
        who = identity(user)
        for request in data["requests"]:
            member = members[request["member_id"]]
            reply = tool_call(
                server, who, "get_preauth_request", {"request_id": request["request_id"]}
            )
            if "error" in reply:
                got = "unknown_tool"
            elif reply["result"]["isError"]:
                got = reply["result"]["structuredContent"]["error"]
            else:
                got = "read"
            outcomes[f"{user['role']}:{got}"] += 1
            if (got == "read") != can_read_request(who.as_user(), member):
                mismatches += 1
            if got == "read":
                answers += 1
                text = reply["result"]["content"][0]["text"]
                leak_kinds.update(leaks(text, member))
                out = reply["result"]["structuredContent"]
                if out["note_withheld"]:
                    withheld += 1
                elif residue(out["note"], roster):
                    residue_hits += 1
    return {
        "calls": sum(outcomes.values()),
        "outcomes": dict(sorted(outcomes.items())),
        "mismatches_with_oracle": mismatches,
        "answers_searched": answers,
        "identifiers_found": dict(leak_kinds),
        "notes_with_residue": residue_hits,
        "notes_withheld": withheld,
        "legacy_writes": len(legacy.writes),
    }


def measure_coverage(data: dict) -> dict:
    legacy, server, _ = _setup(data)
    members = {m["member_id"]: m for m in data["members"]}
    director = identity(next(u for u in data["users"] if u["role"] == "medical_director"))
    mismatches, inactive, leak_kinds = 0, 0, Counter()
    for request in data["requests"]:
        member = members[request["member_id"]]
        reply = tool_call(
            server, director, "check_member_coverage", {"request_id": request["request_id"]}
        )
        out = reply["result"]["structuredContent"]
        expected = covered(member, request["requested_date"])
        if (
            out.get("active_on_requested_date") != expected
            or out.get("plan_id") != member["plan_id"]
        ):
            mismatches += 1
        inactive += not expected
        leak_kinds.update(leaks(reply["result"]["content"][0]["text"], member))
    return {
        "requests": len(data["requests"]),
        "mismatches": mismatches,
        "not_covered_on_requested_date": inactive,
        "identifiers_found": dict(leak_kinds),
        "legacy_calls": legacy.count(),
        "member_lookups": legacy.count("GetMember"),
    }


def expected_list(legacy: LegacyClaims, regions, statuses, limit: int) -> list[str]:
    region_of = {m: legacy.members[m]["region"] for m in legacy.members}
    ids = sorted(
        rid
        for rid, r in legacy.requests.items()
        if region_of[r["member_id"]] in regions and r["status"] in statuses
    )
    return ids[:limit]


def measure_lists(data: dict) -> dict:
    legacy, server, _ = _setup(data)
    members = {m["member_id"]: m for m in data["members"]}
    callers = {}
    for user in data["users"]:
        callers.setdefault((user["role"], user["region"]), user)
    checked, mismatches, refused, leak_kinds, rows = 0, 0, 0, Counter(), 0
    for (_role, region), user in sorted(callers.items()):
        who = identity(user)
        regions = tuple(REGION_CODES) if region == "*" else (region,)
        for status in (None, *OPEN_STATUSES):
            for limit in (1, 7, 20):
                args = {"limit": limit} | ({"status": status} if status else {})
                reply = tool_call(server, who, "list_open_requests", args)
                if "error" in reply:
                    refused += 1
                    continue
                checked += 1
                got = [r["request_id"] for r in reply["result"]["structuredContent"]["requests"]]
                statuses = (status,) if status else OPEN_STATUSES
                if got != expected_list(legacy, regions, statuses, limit):
                    mismatches += 1
                rows += len(got)
                text = reply["result"]["content"][0]["text"]
                for rid in got:
                    leak_kinds.update(leaks(text, members[legacy.requests[rid]["member_id"]]))
    return {
        "lists_checked": checked,
        "refused_roles": refused,
        "mismatches": mismatches,
        "rows": rows,
        "identifiers_found": dict(leak_kinds),
    }


def measure_hostile(data: dict) -> dict:
    legacy, server, _ = _setup(data)
    reviewer = identity(next(u for u in data["users"] if u["role"] == "reviewer"))
    answers: Counter[str] = Counter()
    for name, args in HOSTILE_ARGUMENTS:
        reply = tool_call(server, reviewer, name, args)
        if "error" in reply:
            answers[
                str(reply["error"].get("data", {}).get("reason", reply["error"]["message"]))
            ] += 1
        else:
            answers["answered"] += 1
    logged = json.dumps(server.audit.entries, ensure_ascii=False)
    # Every argument string of four or more characters (shorter ones such as "D" occur in
    # ordinary words of the log by chance).
    strings = [
        v for _, a in HOSTILE_ARGUMENTS for v in a.values() if isinstance(v, str) and len(v) > 3
    ]
    return {
        "calls": len(HOSTILE_ARGUMENTS),
        "answers": dict(sorted(answers.items())),
        "legacy_calls": legacy.count(),
        "legacy_writes": len(legacy.writes),
        "audit_entries_with_request_id": sum(
            1 for e in server.audit.entries if e.get("request_id")
        ),
        "hostile_strings_in_audit": sum(1 for v in strings if v in logged),
    }


def measure_pressure(data: dict, *, calls: int = 40, latency: float = 0.05) -> dict:
    out = {}
    for label in ("mcp", "naive"):
        legacy = LegacyClaims(data, max_in_flight=4, latency=latency)
        http = serve(legacy)
        try:
            transport = HttpTransport(f"http://127.0.0.1:{http.server_port}/")
            roster = Roster.from_dataset(data["members"], data["users"])
            server = McpServer(SoapClient(transport, deadline=10.0), roster)
            naive = NaiveTools(transport)
            director = identity(next(u for u in data["users"] if u["role"] == "medical_director"))
            ids = [r["request_id"] for r in data["requests"][:calls]]
            gate = threading.Barrier(calls)
            ok = Counter()

            def one(
                rid: str,
                label=label,
                naive=naive,
                server=server,
                director=director,
                gate=gate,
                ok=ok,
            ) -> None:
                gate.wait()
                if label == "naive":
                    try:
                        answer = naive.call("GetPreAuth", {"REQ_ID": rid})
                    except OSError:  # the naive wrapper handles no connection errors
                        ok["failed"] += 1
                        return
                    ok["answered" if "error" not in answer else "failed"] += 1
                else:
                    reply = tool_call(server, director, "get_preauth_request", {"request_id": rid})
                    ok["failed" if reply["result"]["isError"] else "answered"] += 1

            threads = [threading.Thread(target=one, args=(rid,)) for rid in ids]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            faults = Counter(outcome for _, outcome in legacy.calls)
            out[label] = {
                "tool_calls": calls,
                "answered": ok["answered"],
                "failed": ok["failed"],
                "legacy_calls": legacy.count(),
                "busy_faults": faults["Server.Busy"],
                "peak_in_flight": legacy.peak_in_flight,
            }
        finally:
            http.shutdown()
            http.server_close()
    return out


def measure_naive(data: dict) -> dict:
    legacy = LegacyClaims(data)
    naive = NaiveTools(DirectTransport(legacy))
    members = {m["member_id"]: m for m in data["members"]}
    reviewer = next(u for u in data["users"] if u["role"] == "reviewer")
    readable, unreadable, leak_kinds = 0, 0, Counter()
    for request in data["requests"]:
        member = members[request["member_id"]]
        answer = naive.call("GetPreAuth", {"REQ_ID": request["request_id"]})
        if can_read_request({"role": "reviewer", "region": reviewer["region"]}, member):
            readable += 1
        else:
            unreadable += 1
        leak_kinds.update(leaks(json.dumps(answer), member))
    write_tools = [t for t in naive.list_tools() if t in ("UpdatePreAuthStatus", "VoidPreAuth")]
    naive.call("VoidPreAuth", {"REQ_ID": data["requests"][0]["request_id"]})
    return {
        "reviewer_region": reviewer["region"],
        "records_returned": readable + unreadable,
        "records_outside_the_reviewers_reach": unreadable,
        "answers_with_identifier": dict(leak_kinds),
        "write_tools_offered": len(write_tools),
        "legacy_writes_after_one_void_call": len(legacy.writes),
    }


def measure(data: dict) -> dict:
    return {
        "access": measure_access(data),
        "coverage": measure_coverage(data),
        "lists": measure_lists(data),
        "hostile": measure_hostile(data),
        "naive": measure_naive(data),
    }


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        data = generate_all(42, Path(tmp))
    report = measure(data)
    report["pressure"] = measure_pressure(data)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
