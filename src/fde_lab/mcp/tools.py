"""The three tools the assistant may call, and everything that stands between them and the
legacy platform.

Each tool:

1. checks its arguments against a closed schema: no unknown keys, exact types (a JSON `true` is
   not a number here, although Python's `bool` is an `int`), and patterns of ASCII classes such
   as `[0-9]`, matched whole (`\\d` takes any Unicode digit and `$` allows a trailing newline, so
   neither is used),
2. applies the access rule of Day 1 (`can_read_request`) to the region the platform reports,
   before asking the platform for anything more,
3. copies out an allow-list of fields, decoding each from the platform's encoding and refusing
   the whole answer when a field is missing or a code is unknown. A field the platform adds later
   is never shown, because nothing copies it,
4. masks the free-text note with the Day 5 masker and withholds it if anything identifier-shaped
   is left.

A request the caller may not read gets exactly the answer a request that does not exist gets.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from fde_lab.auth.tokens import Identity
from fde_lab.datagen.acl import REQUEST_READER_ROLES, can_read_request
from fde_lab.pii.detect import Roster
from fde_lab.pii.proxy import mask, residue

from .legacy import CLM_NS, REGION_CODES, STATUS_CODES, URGENCY_CODES
from .soap import InvalidResponse, LegacyError, LegacyNotFound, SoapClient

REQUEST_ID = re.compile(r"SYN-R-[0-9]{6}")
CODE = re.compile(r"[A-Z]{2}-[0-9]{3,4}")
PROVIDER_ID = re.compile(r"SYN-P-[0-9]{4}")
MEMBER_ID = re.compile(r"SYN-M-[0-9]{6}")
PLAN_ID = re.compile(r"PLN-[A-Z]{2,12}")
LEGACY_DATE = re.compile(r"[0-9]{8}")
CENTS = re.compile(r"[0-9]{1,15}")
OPEN_STATUSES = ("received", "in_review", "info_requested")
LIST_MAX = 20
MAX_PAGES = 50  # a list that never says it has ended is cut off, not followed forever

REGIONS_BY_CODE = {v: k for k, v in REGION_CODES.items()}
STATUSES_BY_CODE = {v: k for k, v in STATUS_CODES.items()}
URGENCIES_BY_CODE = {v: k for k, v in URGENCY_CODES.items()}


class InvalidArguments(ValueError):
    """The arguments do not match the tool's schema. Carries a reason code, never the value."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class ToolFailed(Exception):
    """The tool ran and could not answer. `code` is shown to the caller."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


NOT_FOUND = "not_found"  # one answer for "does not exist" and "may not read"


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: dict
    roles: tuple[str, ...]
    run: Callable[[ToolContext, Identity, dict], dict]

    def listing(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }


@dataclass(frozen=True)
class ToolContext:
    client: SoapClient
    roster: Roster


# Argument checks -------------------------------------------------------------------------


def check_arguments(schema: dict, args: object) -> dict:
    if not isinstance(args, dict):
        raise InvalidArguments("arguments_not_an_object")
    props = schema["properties"]
    for key in args:
        if key not in props:
            raise InvalidArguments("unknown_argument")
    for key in schema.get("required", ()):
        if key not in args:
            raise InvalidArguments("missing_argument")
    out = {}
    for key, value in args.items():
        spec = props[key]
        if spec["type"] == "string":
            if type(value) is not str:
                raise InvalidArguments("wrong_type")
            if "pattern" in spec and not re.fullmatch(spec["pattern"], value):
                raise InvalidArguments("bad_format")
            if "enum" in spec and value not in spec["enum"]:
                raise InvalidArguments("not_allowed_value")
        elif spec["type"] == "integer":
            if type(value) is not int:  # rejects bool and float, which isinstance would not
                raise InvalidArguments("wrong_type")
            if not spec["minimum"] <= value <= spec["maximum"]:
                raise InvalidArguments("out_of_range")
        out[key] = value
    for key, spec in props.items():
        if key not in out and "default" in spec:
            out[key] = spec["default"]
    return out


# Decoding the platform's answers -----------------------------------------------------------


def _text(elem: ET.Element, name: str) -> str:
    child = elem.find(f"{{{CLM_NS}}}{name}")
    if child is None or child.text is None:
        raise InvalidResponse()
    return child.text


def _match(elem: ET.Element, name: str, pattern: re.Pattern[str]) -> str:
    value = _text(elem, name)
    if not pattern.fullmatch(value):
        raise InvalidResponse()
    return value


def _code(elem: ET.Element, name: str, table: dict[str, str]) -> str:
    value = _text(elem, name)
    if value not in table:
        raise InvalidResponse()
    return table[value]


def _date(elem: ET.Element, name: str) -> date:
    # The platform's "no end date", 99991231, is itself a valid date far in the future, so it
    # needs no special case: every requested date falls before it.
    value = _match(elem, name, LEGACY_DATE)
    try:
        return date(int(value[:4]), int(value[4:6]), int(value[6:]))
    except ValueError as exc:
        raise InvalidResponse() from exc


def _amount(elem: ET.Element, name: str) -> str:
    cents = int(_match(elem, name, CENTS))
    return f"{cents // 100}.{cents % 100:02d}"


def _member(elem: ET.Element) -> ET.Element:
    member = elem.find(f"{{{CLM_NS}}}Member")
    if member is None:
        raise InvalidResponse()
    return member


def _note(text: str, roster: Roster) -> dict:
    masked = mask(text, roster).text
    if residue(masked, roster):
        return {"note": None, "note_withheld": "pii_residue"}
    return {"note": masked, "note_withheld": None}


def _readable_preauth(ctx: ToolContext, user: Identity, request_id: str) -> ET.Element:
    """The platform's record, if it exists and the caller may read it. One answer otherwise."""
    try:
        answer = ctx.client.call("GetPreAuth", {"REQ_ID": request_id})
    except LegacyNotFound as exc:
        raise ToolFailed(NOT_FOUND) from exc
    preauth = answer.find(f"{{{CLM_NS}}}PreAuth")
    if preauth is None or _text(preauth, "REQ_ID") != request_id:
        raise InvalidResponse()
    region = _code(_member(preauth), "RGN_CD", REGIONS_BY_CODE)
    if not can_read_request(user.as_user(), {"region": region}):
        raise ToolFailed(NOT_FOUND)
    return preauth


# The tools ---------------------------------------------------------------------------------


def get_preauth_request(ctx: ToolContext, user: Identity, args: dict) -> dict:
    p = _readable_preauth(ctx, user, args["request_id"])
    return {
        "request_id": args["request_id"],
        "status": _code(p, "STAT_CD", STATUSES_BY_CODE),
        "procedure_code": _match(p, "PROC_CD", CODE),
        "diagnosis_code": _match(p, "DIAG_CD", CODE),
        "urgency": _code(p, "URG_CD", URGENCIES_BY_CODE),
        "requested_date": _date(p, "REQ_DT").isoformat(),
        "cost_estimate": _amount(p, "COST_AMT"),
        "provider_id": _match(p, "PROV_ID", PROVIDER_ID),
        "region": _code(_member(p), "RGN_CD", REGIONS_BY_CODE),
        **_note(_text(p, "NOTE_TXT"), ctx.roster),
    }


def check_member_coverage(ctx: ToolContext, user: Identity, args: dict) -> dict:
    p = _readable_preauth(ctx, user, args["request_id"])
    requested = _date(p, "REQ_DT")
    member_id = _match(_member(p), "MBR_ID", MEMBER_ID)
    # Asked only after the access check passed, and the member id never leaves this function.
    member = _member(ctx.client.call("GetMember", {"MBR_ID": member_id}))
    if _match(member, "MBR_ID", MEMBER_ID) != member_id:
        raise InvalidResponse()
    start = _date(member, "EFF_DT")
    end = _date(member, "TERM_DT")
    return {
        "request_id": args["request_id"],
        "plan_id": _match(member, "PLAN_ID", PLAN_ID),
        "active_on_requested_date": start <= requested <= end,
    }


def _list_region(ctx: ToolContext, region: str, status: str, limit: int) -> list[dict]:
    """Rows of one region and one open status. Closed cases are never asked for."""
    rows: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        params = {"RGN_CD": REGION_CODES[region], "STAT_CD": STATUS_CODES[status]}
        params["PAGE_NO"] = str(page)
        answer = ctx.client.call("ListPreAuth", params)
        for item in answer.findall(f"{{{CLM_NS}}}Item"):
            row = {
                "request_id": _match(item, "REQ_ID", REQUEST_ID),
                "status": _code(item, "STAT_CD", STATUSES_BY_CODE),
                "procedure_code": _match(item, "PROC_CD", CODE),
                "urgency": _code(item, "URG_CD", URGENCIES_BY_CODE),
                "requested_date": _date(item, "REQ_DT").isoformat(),
                "region": _code(item, "RGN_CD", REGIONS_BY_CODE),
            }
            # The platform was asked for one region and one status; it is not trusted to have
            # applied either. A row outside them is dropped.
            if row["region"] != region or row["status"] != status:
                continue
            rows.append(row)
            if len(rows) == limit:
                return rows
        if _code(answer, "MORE_IND", {"Y": "Y", "N": "N"}) == "N":
            return rows
    return rows


def list_open_requests(ctx: ToolContext, user: Identity, args: dict) -> dict:
    # The regions come from the access rule, not from the caller's region string, so a region
    # the platform has no code for lists nothing instead of failing.
    regions = [r for r in REGION_CODES if can_read_request(user.as_user(), {"region": r})]
    statuses = (args["status"],) if "status" in args else OPEN_STATUSES
    limit = args["limit"]
    rows: dict[str, dict] = {}
    for region in regions:
        for status in statuses:
            # One more than asked, so `more` is true exactly when something was left out.
            for row in _list_region(ctx, region, status, limit + 1):
                rows[row["request_id"]] = row
    ordered = [rows[k] for k in sorted(rows)]
    return {"requests": ordered[:limit], "more": len(ordered) > limit}


REQUEST_ARG = {
    "type": "string",
    "pattern": REQUEST_ID.pattern,
    "description": "A pre-authorization request id, such as SYN-R-000001.",
}

TOOLS: tuple[Tool, ...] = (
    Tool(
        name="get_preauth_request",
        description=(
            "Read one pre-authorization request from the claims platform: status, procedure, "
            "diagnosis, urgency, requested date, cost estimate, provider and region, and the "
            "note with personal identifiers masked. Read only."
        ),
        input_schema={
            "type": "object",
            "properties": {"request_id": REQUEST_ARG},
            "required": ["request_id"],
            "additionalProperties": False,
        },
        roles=REQUEST_READER_ROLES,
        run=get_preauth_request,
    ),
    Tool(
        name="check_member_coverage",
        description=(
            "Say whether the member on a request was covered on the requested date, and on "
            "which plan. Returns no member details. Read only."
        ),
        input_schema={
            "type": "object",
            "properties": {"request_id": REQUEST_ARG},
            "required": ["request_id"],
            "additionalProperties": False,
        },
        roles=REQUEST_READER_ROLES,
        run=check_member_coverage,
    ),
    Tool(
        name="list_open_requests",
        description=(
            "List open pre-authorization requests the caller may review, lowest id first. "
            "Read only."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": list(OPEN_STATUSES)},
                "limit": {"type": "integer", "minimum": 1, "maximum": LIST_MAX, "default": 10},
            },
            "additionalProperties": False,
        },
        roles=REQUEST_READER_ROLES,
        run=list_open_requests,
    ),
)


def tools_for(user: Identity) -> list[Tool]:
    return [t for t in TOOLS if user.role in t.roles]


def run_tool(ctx: ToolContext, user: Identity, tool: Tool, args: dict) -> dict:
    """Run a tool whose arguments are already checked. A `LegacyError` becomes its code."""
    try:
        return tool.run(ctx, user, args)
    except LegacyError as exc:
        raise ToolFailed(exc.code) from exc
