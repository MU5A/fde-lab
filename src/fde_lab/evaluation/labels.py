"""What a person says a note states: three answers, checked and saved one case at a time.

"unclear" is an answer, never a default. A label carries a hash of the note it was given for, so a
note edited afterwards cannot keep its old label.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import textwrap
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from .cases import Case

UNCLEAR = "unclear"
NOT_STATED = "not stated"
UNIT_DAYS = {"day": 1, "week": 7, "month": 30, "year": 365}
RED_FLAG = {"y": "yes", "n": "no", "u": UNCLEAR}
DOCUMENTS = {"a": "attached", "f": "to follow", "u": UNCLEAR}
_LENGTH = re.compile(r"(\d{1,4}) ?(day|week|month|year)s?")


class BadLabel(ValueError):
    pass


@dataclass(frozen=True)
class Label:
    case_id: str
    note_sha256: str
    treatment: str  # as typed: "6 weeks", "3 weeks + 10 days", "not stated" or "unclear"
    red_flag: str
    documents: str
    comment: str = ""


def note_hash(note: str) -> str:
    return hashlib.sha256(note.encode()).hexdigest()


def treatment_days(text: str) -> int | None:
    """Days for a typed length, 0 for "not stated", None for "unclear"."""
    if text == UNCLEAR:
        return None
    if text == NOT_STATED:
        return 0
    total = 0
    for part in text.split("+"):
        m = _LENGTH.fullmatch(part.strip())
        if not m or int(m[1]) == 0:
            raise BadLabel("type a length such as 6 weeks, or 3 weeks + 10 days")
        total += int(m[1]) * UNIT_DAYS[m[2]]
    return total


def read_treatment(typed: str) -> str:
    text = " ".join(typed.lower().split())
    text = {"n": NOT_STATED, "u": UNCLEAR}.get(text, text)
    treatment_days(text)
    return text


def _choice(options: dict[str, str]) -> Callable[[str], str]:
    def read(typed: str) -> str:
        try:
            return options[typed.strip().lower()]
        except KeyError:
            raise BadLabel("type one of: " + ", ".join(options)) from None

    return read


def check(label: Label, cases: dict[str, Case]) -> None:
    case = cases.get(label.case_id)
    if case is None:
        raise BadLabel(f"{label.case_id}: no such case")
    if label.note_sha256 != note_hash(case.note):
        raise BadLabel(f"{label.case_id}: the note changed after it was labelled")
    if label.red_flag not in RED_FLAG.values() or label.documents not in DOCUMENTS.values():
        raise BadLabel(f"{label.case_id}: an answer is not one of the choices")
    treatment_days(label.treatment)


def load_labels(path: Path, cases: list[Case]) -> dict[str, Label]:
    if not path.exists():
        return {}
    by_id = {c.case_id: c for c in cases}
    out: dict[str, Label] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            label = Label(**json.loads(line))
        except (TypeError, ValueError) as exc:
            raise BadLabel("a line in the labels file cannot be read") from exc
        check(label, by_id)
        if label.case_id in out:
            raise BadLabel(f"{label.case_id}: labelled twice")
        out[label.case_id] = label
    return out


def save_labels(path: Path, labels: dict[str, Label]) -> None:
    """Replace the file in one step, so a stop in the middle never loses earlier answers."""
    rows = [json.dumps(asdict(labels[k]), ensure_ascii=False) for k in sorted(labels)]
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("\n".join(rows) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def show(case: Case, position: int, total: int) -> str:
    """Everything the labeller sees about a case. No request id, no gold label, no model answer."""
    return "\n".join(
        [
            "",
            "=" * 78,
            f"{case.case_id}  ({position} of {total})   {case.procedure}   marked {case.urgency}",
            "-" * 78,
            textwrap.fill(case.note, 78),
            "-" * 78,
        ]
    )


QUESTIONS = (
    (
        "treatment",
        "How long has treatment for this problem been tried?\n"
        "  type the length the note gives (written like 11 days, or 2 months + 5 days),\n"
        "  n = the note gives none, u = unclear: ",
        read_treatment,
    ),
    (
        "red_flag",
        "Does the note report a red flag?  y / n / u = unclear: ",
        _choice(RED_FLAG),
    ),
    (
        "documents",
        "Supporting documents?  a = came with the note, f = to follow, u = unclear: ",
        _choice(DOCUMENTS),
    ),
    ("comment", "Comment (optional, Enter to skip): ", str.strip),
)


def _ask(prompt: str, read: Callable, ask: Callable[[str], str], say: Callable) -> str:
    while True:
        try:
            return read(ask(prompt))
        except BadLabel as exc:
            say(f"  Not saved: {exc}")


def label_all(
    cases: list[Case],
    path: Path,
    *,
    ask: Callable[[str], str] = input,
    say: Callable[[str], None] = print,
    redo: str | None = None,
) -> dict[str, Label]:
    """Ask about every case without a label, or only `redo`, saving after each case."""
    labels = load_labels(path, cases)
    if redo is not None and redo not in {c.case_id for c in cases}:
        raise BadLabel(f"{redo}: no such case")
    for position, case in enumerate(cases, 1):
        if case.case_id != redo if redo else case.case_id in labels:
            continue
        say(show(case, position, len(cases)))
        answers = {key: _ask(prompt, read, ask, say) for key, prompt, read in QUESTIONS}
        labels[case.case_id] = Label(case.case_id, note_hash(case.note), **answers)
        save_labels(path, labels)
    return labels
