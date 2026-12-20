"""What the model is asked for, and how its answer is checked.

The model does not decide a route and does no arithmetic. It reads the masked note and answers four
small questions: how long prior treatment lasted (the number and unit as written), whether a
red-flag finding is reported, and whether supporting documents are attached or to follow. Code
checks the answer before using any of it:

- the number and unit must appear together in the note, so "10 weeks" cannot become 70 and a
  length cannot be invented (a reply with no length counts as 0 days, which can only send a
  request to clinical review),
- the documents status must be stated in the note in words from a short list, so phrasing outside
  it ("records enclosed", "will fax") goes to a person,
- weeks are turned into days here, not by the model.

An answer that fails any check is not used; the request goes to a person. What the checks cannot
catch: a red flag the model misses or invents, and a note that states both a length the model did
not mean and the one it did. docs/inference.md measures what got through.

Two earlier designs were measured on the development split and dropped (see the doc): copying the
sentences out (the checks rejected 224 of 300 answers) and naming sentences by number (the model
counted sentences wrongly).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

UNITS = ("days", "weeks", "none")
STATUSES = ("attached", "to_follow")
MAX_DAYS = 3_650

SCHEMA = {
    "type": "object",
    "properties": {
        "therapy_amount": {"type": "integer"},
        "therapy_unit": {"type": "string", "enum": list(UNITS)},
        "red_flag": {"type": "boolean"},
        "documents_status": {"type": "string", "enum": list(STATUSES)},
    },
    "required": ["therapy_amount", "therapy_unit", "red_flag", "documents_status"],
}

# The two worked examples are invented for this prompt. Neither is a generated request.
SYSTEM = """You read one pre-authorization referral note. Reply with JSON only, using these keys:
- therapy_amount: the number written in the note for how long prior conservative treatment or step
  therapy lasted, exactly as written, without converting it. 0 if the note gives no length.
- therapy_unit: the unit written right after that number, "weeks" or "days", or "none".
- red_flag: true only if the note reports a red-flag finding, such as a neurological deficit or a
  concern for an urgent underlying condition.
- documents_status: "attached" if the note says supporting documents are attached, "to_follow" if
  it says they will follow.

Example note:
Referral for Shoulder ultrasound (PX-0000). Patient [PERSON_1], member id [MEMBER_ID_1]. Presenting
with shoulder pain (DX-000). Patient completed 5 weeks of home exercise. Supporting documents to
follow. Requesting provider: Example Clinic 00.
Example reply:
{"therapy_amount": 5, "therapy_unit": "weeks", "red_flag": false, "documents_status": "to_follow"}

Example note:
Referral for Hip arthroscopy (PX-0001). Patient [PERSON_1], member id [MEMBER_ID_1], phone
[PHONE_1]. Presenting with hip pain (DX-001). Duration of physical therapy: 33 days. New weakness
in both legs noted on examination. Supporting documents attached: imaging report. Requesting
provider: Example Hospital 01.
Example reply:
{"therapy_amount": 33, "therapy_unit": "days", "red_flag": true, "documents_status": "attached"}"""

# The status must be stated in the note in one of these forms, and the other must not be.
STATUS_WORDS = {
    "attached": re.compile(r"\bdocuments attached\b", re.IGNORECASE),
    "to_follow": re.compile(r"\bdocuments to follow\b", re.IGNORECASE),
}


class InvalidFacts(ValueError):
    """The model's answer cannot be used. Carries a code, never the text."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class NoteFacts:
    therapy_days: int
    red_flag: bool
    docs_complete: bool


def parse_facts(note: str, text: str, *, needs_therapy: bool = True) -> NoteFacts:
    """Check the model's answer `text` against the `note` it was shown and return the facts.

    With `needs_therapy` false (the procedure requires no prior treatment, so the rules never read
    its length) the therapy answer is ignored and not checked.
    """
    note = " ".join(note.split())
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise InvalidFacts("not_json") from exc
    if not isinstance(data, dict):
        raise InvalidFacts("not_an_object")
    for key in SCHEMA["required"]:
        if key not in data:
            raise InvalidFacts("missing_key")
    amount, unit, status = data["therapy_amount"], data["therapy_unit"], data["documents_status"]
    if not isinstance(amount, int) or isinstance(amount, bool) or unit not in UNITS:
        raise InvalidFacts("type")
    if not isinstance(data["red_flag"], bool) or status not in STATUSES:
        raise InvalidFacts("type")

    if not needs_therapy:
        days = 0
    elif unit == "none":
        if amount != 0:
            raise InvalidFacts("amount_without_unit")
        days = 0
    else:
        if not 0 < amount <= MAX_DAYS:
            raise InvalidFacts("therapy_amount_range")
        if not re.search(rf"(?<![\d.,]){amount} {unit}\b", note):
            raise InvalidFacts("amount_not_in_note")
        days = amount * 7 if unit == "weeks" else amount
        if days > MAX_DAYS:
            raise InvalidFacts("therapy_amount_range")

    other = "to_follow" if status == "attached" else "attached"
    if not STATUS_WORDS[status].search(note) or STATUS_WORDS[other].search(note):
        raise InvalidFacts("status_not_in_note")

    return NoteFacts(
        therapy_days=days,
        red_flag=data["red_flag"],
        docs_complete=status == "attached",
    )
