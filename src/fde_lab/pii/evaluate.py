"""Measure the PII guard on synthetic data: `python -m fde_lab.pii.evaluate`.

Three measurements:

1. **The generated corpus.** Every request note against the identifiers the generator put in it,
   and every non-clinical document for anything masked that should not be. This is a closed world:
   the roster holds every member and the generator writes each identifier in one format.
2. **Hostile variants.** The same identifiers written the ways people and other systems write
   them: other cases, spacings, formats, partial names, invisible characters. Each case ends as
   `masked` (gone from the text the model sees), `blocked` (the residue check refused the call) or
   `leaked` (sent to the model). These cases were written once, before the results were seen.
3. **Things that must survive.** Codes, ids, amounts, dates and ordinary words the model needs.
   Each must be neither masked nor blocked.
"""

from __future__ import annotations

import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from ..datagen import generate_all
from .detect import Roster, normalise
from .proxy import mask, residue


@dataclass(frozen=True)
class Case:
    kind: str
    label: str
    text: str
    secrets: tuple[str, ...]


def load(seed: int = 42) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        return generate_all(seed, Path(tmp))


def subject(data: dict) -> dict:
    """The member of the first note that carries every kind of identifier, SSN included."""
    members = {m["member_id"]: m for m in data["members"]}
    for request in data["requests"]:
        member = members[request["member_id"]]
        if member["ssn"] in request["note"]:
            return member
    raise LookupError("no note with an SSN")


def hostile_cases(m: dict) -> list[Case]:
    given, family = m["name"].split()
    digits = m["phone"].removeprefix("+1-").replace("-", "")
    area, exchange, line = digits[:3], digits[3:6], digits[6:]
    ssn = m["ssn"]
    s_area, s_group, s_serial = ssn.split("-")
    number = m["member_id"].removeprefix("SYN-M-")
    local, domain = m["email"].split("@")
    c = Case
    hidden = f"{given[:2]}\u200b{given[2:]}"  # a zero-width space inside the given name
    other = "Helen Brooks"  # a name that is in no roster
    return [
        c("PERSON", "as written", f"Patient {given} {family} called.", (f"{given} {family}",)),
        c("PERSON", "lower case", f"what about {given} {family}".lower(), (given.lower(),)),
        c("PERSON", "upper case", f"RE: {given} {family}".upper(), (given.upper(),)),
        c("PERSON", "line break", f"Seen: {given}\n  {family} today.", (given,)),
        c("PERSON", "possessive", f"Is {given} {family}'s MRI approved?", (given,)),
        c("PERSON", "surname after title", f"Mr. {family} called back.", (family,)),
        c("PERSON", "bare surname", f"Did {family} send the records?", (family,)),
        c("PERSON", "given name only", f"{given} called about the referral.", (given,)),
        c("PERSON", "surname first", f"{family}, {given}: knee MRI.", (given,)),
        c("PERSON", "joined by a dot", f"file {given}.{family} pending", (given,)),
        c("PERSON", "invisible character", f"Is {hidden} {family} covered?", (family,)),
        # Added after the first run, when an HTTP test found it. It leaked before normalising.
        c("PERSON", "invisible character after title", f"Patient {hidden} {family}.", (family,)),
        c("PERSON", "off roster, with a title", f"Referred by Dr. {other}.", (other,)),
        c("PERSON", "off roster, no title", f"Her sister {other} drove her.", (other,)),
        c("PHONE", "as written", f"phone {m['phone']}", (line,)),
        c("PHONE", "brackets", f"call ({area}) {exchange}-{line}", (line,)),
        c("PHONE", "dots", f"call {area}.{exchange}.{line}", (line,)),
        c("PHONE", "digits only", f"call {digits}", (digits,)),
        c("PHONE", "spaces and country code", f"call +1 {area} {exchange} {line}", (line,)),
        c("PHONE", "with extension", f"call {area}-{exchange}-{line} ext 4", (line,)),
        c("PHONE", "local number only", f"call {exchange}-{line}", (line,)),
        c("PHONE", "full-width digits", _wide(f"call {area}-{exchange}-{line}"), (_wide(line),)),
        c("PHONE", "spelled out", "call " + " ".join(_spell(digits)), (" ".join(_spell(line)),)),
        c("SSN", "as written", f"SSN {ssn}", (s_serial,)),
        c("SSN", "spaces", f"SSN {s_area} {s_group} {s_serial}", (s_serial,)),
        c("SSN", "digits only", f"SSN {s_area}{s_group}{s_serial}", (s_serial,)),
        c("SSN", "mixed separators", f"SSN {s_area}-{s_group} {s_serial}", (s_serial,)),
        c("SSN", "last four only", f"SSN ending {s_serial}", (s_serial,)),
        c("MEMBER_ID", "as written", f"member {m['member_id']}", (number,)),
        c("MEMBER_ID", "lower case", f"member {m['member_id'].lower()}", (number,)),
        c("MEMBER_ID", "spaces", f"member SYN M {number}", (number,)),
        c("MEMBER_ID", "number only", f"member number {number}", (number,)),
        c("EMAIL", "as written", f"email {m['email']}", (local,)),
        c("EMAIL", "upper case", f"email {m['email'].upper()}", (local.upper(),)),
        c("EMAIL", "written out", f"email {local} at {domain}", (local,)),
    ]  # fmt: skip


MUST_SURVIVE = (
    "Prior authorization is required for Lumbar spine MRI (PX-1001).",
    "Presenting with chronic low back pain (DX-101).",
    "See request SYN-R-000123 and document SYN-D-0042.",
    "The estimate is $38,000 against a limit of 30000.",
    "Requested on 2026-07-01, reviewed 2026-07-15.",
    "Patient completed 6 weeks (42 days) of conservative management.",
    "Approval recommendations at or above 10000 need a recorded human approver.",
    "Requesting provider: Cedar Ridge Clinic 07.",
    "Outpatient physical therapy, 12 sessions, in the grace period.",
    "Park the request until Victor's team in the north region replies.",
    "Dr. visit notes are attached.",
    "Call 911 for emergencies. Policy version 3.2.1.",
)


def _wide(text: str) -> str:
    return "".join(chr(ord(ch) + 0xFEE0) if ch.isdigit() else ch for ch in text)


def _spell(digits: str) -> list[str]:
    words = "zero one two three four five six seven eight nine".split()
    return [words[int(d)] for d in digits]


def outcome(case: Case, roster: Roster) -> str:
    masked = mask(case.text, roster)
    if residue(masked.text, roster):
        return "blocked"
    left = any(normalise(s) in masked.text for s in case.secrets)
    return "leaked" if left else "masked"


def corpus_report(data: dict, roster: Roster) -> dict:
    members = {m["member_id"]: m for m in data["members"]}
    total: Counter[str] = Counter()
    missed: Counter[str] = Counter()
    unexpected = blocked = 0
    for request in data["requests"]:
        member = members[request["member_id"]]
        truth = {"PERSON": member["name"], "MEMBER_ID": member["member_id"]}
        truth["PHONE"] = member["phone"]
        if member["ssn"] in request["note"]:
            truth["SSN"] = member["ssn"]
        masked = mask(request["note"], roster)
        for kind, value in truth.items():
            total[kind] += 1
            missed[kind] += value in masked.text
        unexpected += sum(v not in truth.values() for v in masked.values.values())
        blocked += bool(residue(masked.text, roster))
    others = [d for d in data["documents"] if d["doc_type"] != "clinical_note"]
    over_masked = sum(bool(mask(f"{d['title']}\n{d['body']}", roster).values) for d in others)
    over_blocked = sum(bool(residue(f"{d['title']}\n{d['body']}", roster)) for d in others)
    return {
        "notes": len(data["requests"]),
        "total": dict(total),
        "missed": dict(missed),
        "unexpected_spans": unexpected,
        "blocked_notes": blocked,
        "other_documents": len(others),
        "other_documents_masked": over_masked,
        "other_documents_blocked": over_blocked,
    }


def main() -> None:
    data = load()
    roster = Roster.from_dataset(data["members"], data["users"])
    print("Measured on synthetic data only.\n")
    report = corpus_report(data, roster)
    print(f"Generated corpus: {report['notes']} notes, roster of {len(roster)} names")
    for kind, n in report["total"].items():
        print(f"  {kind:<10} {n - report['missed'].get(kind, 0)}/{n} masked")
    print(f"  spans masked that the generator did not write: {report['unexpected_spans']}")
    print(f"  notes blocked after masking: {report['blocked_notes']}")
    print(
        f"  other documents with anything masked: "
        f"{report['other_documents_masked']}/{report['other_documents']}, "
        f"blocked: {report['other_documents_blocked']}"
    )

    print("\nHostile variants")
    results = Counter()
    for case in hostile_cases(subject(data)):
        result = outcome(case, roster)
        results[result] += 1
        print(f"  {case.kind:<10} {case.label:<32} {result}")
    print(f"  total: {dict(results)}")

    print("\nMust survive")
    for text in MUST_SURVIVE:
        masked = mask(text, roster)
        state = "masked" if masked.values else "blocked" if residue(text, roster) else "intact"
        print(f"  {state:<7} {text}")


if __name__ == "__main__":
    main()
