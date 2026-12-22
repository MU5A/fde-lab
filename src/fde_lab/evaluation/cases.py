"""The twenty requests that are labelled by hand.

If you are about to label, stop reading here and run the tool: this file says how the cases were
chosen, and knowing that would bias the labels.

The requests come from the held-out split, from those whose route depends on the note. They are
taken by a fixed rule, five for each reason a note can lead to, in the order of a hash of the
request id, so nobody picked them for being easy. The set is therefore balanced by design and says
nothing about how often each reason occurs.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from ..datagen.reference import PROCEDURES
from ..inference.evaluate import split
from ..inference.triage import decided_by_record, record_facts_from_dataset

PER_REASON = 5
_NAMES = {p.code: p.name for p in PROCEDURES}


@dataclass(frozen=True)
class Case:
    """What the labeller may see, plus the request id, which is never shown."""

    case_id: str
    request_id: str
    procedure: str
    urgency: str
    note: str


def _order(salt: str, request_id: str) -> str:
    return hashlib.sha256(f"{salt}{request_id}".encode()).hexdigest()


def select(data: dict) -> list[str]:
    """The request ids, in the order they are labelled."""
    records = record_facts_from_dataset(data)
    reasons = {g["request_id"]: g["reason"] for g in data["truth"]}
    by_reason: dict[str, list[str]] = defaultdict(list)
    for r in split(data["requests"], "test"):
        if not decided_by_record(records[r["request_id"]]):
            by_reason[reasons[r["request_id"]]].append(r["request_id"])
    chosen = [
        rid
        for ids in by_reason.values()
        for rid in sorted(ids, key=lambda i: _order("", i))[:PER_REASON]
    ]
    return sorted(chosen, key=lambda i: _order("shuffle:", i))


def load_cases(data: dict, path: Path) -> list[Case]:
    """Join the rewritten notes to their requests. A missing or extra note is an error."""
    notes = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row["request_id"] in notes:
            raise ValueError(f"two notes for {row['request_id']}")
        notes[row["request_id"]] = row["note"]
    chosen = select(data)
    if set(notes) != set(chosen):
        raise ValueError("the notes are not for the selected requests")
    requests = {r["request_id"]: r for r in data["requests"]}
    return [
        Case(
            f"C{n:02d}",
            rid,
            _NAMES[requests[rid]["procedure_code"]],
            requests[rid]["urgency"],
            notes[rid],
        )
        for n, rid in enumerate(chosen, 1)
    ]
