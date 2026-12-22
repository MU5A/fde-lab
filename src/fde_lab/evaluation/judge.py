"""An automatic judge, and the test of whether it can be trusted.

The judge is shown a note and a proposed reading of it and says whether the reading is right. Each
case gives four proposals: the reference reading, and the same reading with one answer changed. So
the right verdict is known for every proposal, and wrong passes and wrong failures can be counted.

The prompt was written once and not tuned. `FALSE_FIRST` is the same prompt with the two verdicts
named in the other order. A judge that reads the note gives the same verdicts for both.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace

from ..inference.client import ModelUnavailable, Reply
from ..pii.detect import Roster
from ..pii.proxy import PiiBlocked, PiiProxy

NONE = "not stated"
SCHEMA = {
    "type": "object",
    "properties": {"correct": {"type": "boolean"}},
    "required": ["correct"],
}
SYSTEM = """You check a proposed reading of a pre-authorization referral note. Reply with JSON only:
{"correct": true} if every line of the proposed reading matches the note, {"correct": false} if any
line does not.

- treatment tried: how long treatment for the problem has been tried, "not stated" if the note gives
  no length. How long the patient has had the problem is not treatment.
- red flag: "yes" if the note reports a sign of something serious now, such as new weakness,
  numbness, or a suspected infection, fracture or cancer.
- documents: "attached" if supporting documents came with the note, "to follow" if they will come
  later."""
_TRUE_FIRST = """{"correct": true} if every line of the proposed reading matches the note, \
{"correct": false} if any
line does not."""
_SWAPPED = """{"correct": false} if any line of the proposed reading does not match the note, \
{"correct": true} if every
line does."""
FALSE_FIRST = SYSTEM.replace(_TRUE_FIRST, _SWAPPED)


@dataclass(frozen=True)
class Reading:
    treatment: str  # "7 weeks", "25 days" or "not stated"
    red_flag: str
    documents: str


@dataclass(frozen=True)
class Proposal:
    case_id: str
    kind: str  # "right", or the answer that was changed
    note: str
    reading: Reading


def proposals(case_id: str, note: str, right: Reading) -> list[Proposal]:
    if right.treatment == NONE:
        other = "6 weeks"
    else:
        amount, unit = right.treatment.split()
        other = f"{int(amount) + 14} {unit}"
    changed = {
        "right": right,
        "treatment": replace(right, treatment=other),
        "red_flag": replace(right, red_flag="no" if right.red_flag == "yes" else "yes"),
        "documents": replace(
            right, documents="to follow" if right.documents == "attached" else "attached"
        ),
    }
    return [Proposal(case_id, kind, note, reading) for kind, reading in changed.items()]


def prompt(p: Proposal) -> str:
    return (
        f"Note:\n{p.note}\n\nProposed reading:\n- treatment tried: {p.reading.treatment}\n"
        f"- red flag: {p.reading.red_flag}\n- documents: {p.reading.documents}"
    )


def verdict(
    chat: Callable[[str, str, dict], Reply], roster: Roster, p: Proposal, system: str = SYSTEM
) -> bool | None:
    """The judge's answer, or None if it gave none that can be read. The judge sees masked text."""
    try:
        text = PiiProxy(lambda user: chat(system, user, SCHEMA).text, roster)(prompt(p))
        answer = json.loads(text)["correct"]
    except (ModelUnavailable, PiiBlocked, ValueError, KeyError, TypeError):
        return None
    return answer if isinstance(answer, bool) else None


def score(results: list[tuple[Proposal, bool | None]]) -> dict:
    """Counts only. A proposal without a verdict is counted and never dropped."""
    n: Counter[str] = Counter()
    passed: Counter[str] = Counter()
    for p, v in results:
        n[p.kind] += 1
        passed[p.kind] += v is True
    right = [(p, v) for p, v in results if p.kind == "right"]
    wrong = [(p, v) for p, v in results if p.kind != "right"]
    return {
        "proposals": len(results),
        "no_verdict": sum(v is None for _, v in results),
        "right_readings": len(right),
        "right_readings_failed": sum(v is False for _, v in right),
        "wrong_readings": len(wrong),
        "wrong_readings_passed": sum(v is True for _, v in wrong),
        "passed_by_kind": {k: f"{passed[k]} of {n[k]}" for k in n},
        "verdicts_correct": sum(v is (p.kind == "right") for p, v in results),
        "always_saying_wrong_would_get": len(wrong),
    }
