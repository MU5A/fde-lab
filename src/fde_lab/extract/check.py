"""Check what was read against the directory and against the rest of the page.

A single field can be misread into another valid value: one digit of a member id read as another
gives a different member who exists. Nothing on that line can show it. What can show it is a second
source that would have to be misread in the same way: the name and date of birth on the form must
match the directory's record for that id, the procedure code must agree with the referral in the
note, the diagnosis must belong to the procedure, the amount must fall in the fee schedule's range
for the procedure, and the requested date must come before the fax machine's own stamp.

`cross_checks=False` turns the cross-checks off and keeps only the lookups. It exists to measure
what the cross-checks catch (see evaluate.py), and is never used to accept a form.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from ..approval.model import TrustedRequest
from ..datagen.reference import APPROVAL_THRESHOLD, DIAGNOSES, PROCEDURES
from .extract import (
    NAME_MATCH,
    Extraction,
    Unreadable,
    fold_word,
    parse_procedure_code,
    read_form,
    similarity,
)

PROCEDURE = {p.code: p for p in PROCEDURES}
# Acme's fee schedule. Simulated as each procedure's base cost, from 0.75 to 1.5 times. The
# generator draws costs from 0.9 to 1.25 times; the wider band is deliberate, so the check does not
# lean on knowing the generator's range.
FEE_SCHEDULE = {p.code: (int(p.base_cost * 0.75), int(p.base_cost * 1.5)) for p in PROCEDURES}
# An amount this close to the sign-off threshold is keyed by a person whatever else is true: one
# misread digit could move it across.
NEAR_THRESHOLD = (int(APPROVAL_THRESHOLD * 0.8), int(APPROVAL_THRESHOLD * 1.25))
MAX_FAX_DELAY_DAYS = 30


class NeedsVerification(Exception):
    """The form cannot go into the claims platform without a person. Carries reason codes."""

    def __init__(self, reasons: list[str]):
        super().__init__(", ".join(reasons))
        self.reasons = list(reasons)


@dataclass(frozen=True)
class Directory:
    """The member and provider directories. Simulated from the generated dataset."""

    members: dict[str, dict]
    providers: dict[str, dict]

    @classmethod
    def from_dataset(cls, data: dict) -> Directory:
        return cls(
            {m["member_id"]: m for m in data["members"]},
            {p["provider_id"]: p for p in data["providers"]},
        )


def _note_procedure_codes(note: str) -> set[str]:
    codes = set()
    for token in note.split():
        token = token.strip("().,;:'`")
        if 6 <= len(token) <= 9 and token[:1] in "Pp":
            try:
                codes.add(parse_procedure_code(token)[0])
            except Unreadable:
                pass
    return codes


def check(ex: Extraction, directory: Directory, cross_checks: bool = True) -> Extraction:
    reasons = ex.reasons
    member_id = ex.value("member_id")
    member = directory.members.get(member_id) if member_id else None
    if member_id and member is None:
        reasons.append("member_unknown")
    provider_id = ex.value("provider_id")
    if provider_id and provider_id not in directory.providers:
        reasons.append("provider_unknown")
    code = ex.value("procedure_code")
    procedure = PROCEDURE.get(code) if code else None
    if code and procedure is None:
        reasons.append("procedure_unknown")

    for f in (ex.therapy_days, ex.documents_complete):
        if f.status in ("unreadable", "conflict"):
            reasons.append(f"{f.name}_{f.status}")
    if ex.documents_complete.value is True and procedure and procedure.therapy_days_required:
        if ex.therapy_days.status == "missing":
            reasons.append("therapy_days_missing")
    if ex.received is None:
        reasons.append("received_date_unreadable")

    if not cross_checks:
        return ex

    name, dob = ex.value("member_name"), ex.value("dob")
    if member is not None:
        if name is not None and similarity(name, member["name"]) < NAME_MATCH:
            reasons.append("member_name_mismatch")
        if dob is not None and dob != date.fromisoformat(member["dob"]):
            reasons.append("member_dob_mismatch")
    if procedure is not None:
        in_note = _note_procedure_codes(ex.note)
        if in_note - {code}:
            reasons.append("procedure_conflicts_with_note")
        elif code not in in_note and fold_word(procedure.name) not in fold_word(ex.note):
            reasons.append("procedure_not_in_note")
        dx = ex.value("diagnosis_code")
        if dx is not None and dx not in {d for d, _ in DIAGNOSES[code]}:
            reasons.append("diagnosis_not_for_procedure")
        cost = ex.value("cost_estimate")
        if cost is not None:
            low, high = FEE_SCHEDULE[code]
            if not low <= cost <= high:
                reasons.append("cost_outside_fee_schedule")
    cost = ex.value("cost_estimate")
    if cost is not None and NEAR_THRESHOLD[0] <= cost < NEAR_THRESHOLD[1]:
        reasons.append("cost_near_threshold")
    requested = ex.value("requested_date")
    if requested is not None and ex.received is not None:
        if not 0 <= (ex.received - requested).days <= MAX_FAX_DELAY_DAYS:
            reasons.append("requested_date_implausible")
    return ex


def extract(text: str, directory: Directory, cross_checks: bool = True) -> Extraction:
    return check(read_form(text), directory, cross_checks)


def trusted_request(ex: Extraction, directory: Directory, request_id: str) -> TrustedRequest:
    """The facts the Day 6 sign-off gate reads, from an accepted form only.

    A form with any reason raises `NeedsVerification`: its values go to a person to key, and
    nothing read from it reaches the gate until they have.
    """
    if not ex.accepted:
        raise NeedsVerification(ex.reasons)
    member = directory.members[ex.value("member_id")]
    procedure = PROCEDURE[ex.value("procedure_code")]
    return TrustedRequest(
        request_id, member["region"], ex.value("cost_estimate"), procedure.auth_required
    )
