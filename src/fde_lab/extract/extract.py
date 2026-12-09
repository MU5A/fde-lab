"""Read the fields of a scanned pre-authorization form, and decide whether a person must key it.

The output is an `Extraction`: every field with its value and how it was read, and a list of
reasons. A form with no reasons is accepted and goes straight into the claims platform. Any reason
sends it to a person, with the values read so far shown to them. The extractor never guesses: a
value it cannot read, a field it finds twice with different values, or a value that disagrees with
something else on the page is a reason, not a choice.

How a field is read:

1. Lines before "Clinical notes" are the form's fields. A line is matched to a label by similarity
   after folding look-alike characters, so `Mernber lD;` still reads as "Member ID". The note is
   never searched for fields: it is free text written by the provider's office and may contain
   anything, including a line that looks like a field.
2. Each value is parsed for its type. Inside a field whose shape is known (an id, a code, a date,
   an amount) a letter that looks like a digit is read as the digit, so `SYN-M-0O0l23` reads as
   `SYN-M-000123`. Such a field is marked `repaired`.
3. The values are checked against each other and against the directory (see `check`).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher

from .form import FIELDS, LABELS, MONTHS, NOTES_LABEL

OK, REPAIRED, MISSING, UNREADABLE, CONFLICT = "ok", "repaired", "missing", "unreadable", "conflict"
LABEL_MATCH = 0.8
NAME_MATCH = 0.85
WORD_MATCH = 0.75

# Inside a numeric field, these letters are read as the digit they look like.
DIGIT_FOLD = str.maketrans(
    {
        "O": "0",
        "o": "0",
        "D": "0",
        "Q": "0",
        "l": "1",
        "I": "1",
        "i": "1",
        "|": "1",
        "!": "1",
        "S": "5",
        "s": "5",
        "B": "8",
        "Z": "2",
        "z": "2",
        "b": "6",
        "G": "6",
        "g": "9",
        "q": "9",
    }
)
# Inside the letter part of an id or code, these digits are read as letters.
LETTER_FOLD = {"5": "S", "$": "S", "0": "OD", "8": "B", "1": "IL", "2": "Z", "6": "G"}
# For comparing words: look-alikes folded to one letter, everything but letters dropped.
WORD_FOLD = str.maketrans(
    {"0": "o", "1": "l", "i": "l", "|": "l", "5": "s", "8": "b", "2": "z", "6": "b", "9": "g"}
)
JUNK = re.compile(r"[\s\-~_.,'`]")
INVISIBLE = re.compile(r"[​-‏⁠﻿­]")


class Unreadable(ValueError):
    pass


@dataclass(frozen=True)
class Field:
    name: str
    value: object
    status: str
    raw: str | None = None


@dataclass
class Extraction:
    fields: dict[str, Field]
    received: date | None
    therapy_days: Field
    documents_complete: Field
    note: str
    reasons: list[str] = field(default_factory=list)

    @property
    def accepted(self) -> bool:
        return not self.reasons

    def value(self, name: str):
        return self.fields[name].value


def normalise(text: str) -> str:
    """NFKC, so full-width and other compatibility forms become plain characters, and invisible
    characters removed. Look-alikes from other scripts (Cyrillic О) are not folded: a field that
    contains one is unreadable, which sends the form to a person."""
    return INVISIBLE.sub("", unicodedata.normalize("NFKC", text))


def fold_word(s: str) -> str:
    s = s.lower().translate(WORD_FOLD).replace("rn", "m")
    return re.sub(r"[^a-z]", "", s)


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, fold_word(a), fold_word(b)).ratio()


def _ratio_from(a: str, b: str, floor: float) -> float:
    """The similarity of two folded strings, or 0 when it cannot reach `floor`. The cheap upper
    bounds are checked first; the result is the same as computing the ratio, only faster."""
    m = SequenceMatcher(None, a, b)
    if m.real_quick_ratio() < floor or m.quick_ratio() < floor:
        return 0.0
    return m.ratio()


def close(a: str, b: str, threshold: float) -> bool:
    return _ratio_from(fold_word(a), fold_word(b), threshold) >= threshold


_FOLDED_LABELS = {f: fold_word(label) for f, label in LABELS.items()}


def match_label(line: str) -> tuple[str | None, float, str]:
    """The label this line carries, how well it matches, and the text after it."""
    candidates = {m.start() for m in re.finditer(r"[:;.]", line[:40])}
    for m in re.finditer(r"\s+", line):
        candidates.add(m.start())
        if len(candidates) > 12:
            break
    candidates.add(len(line))
    best: tuple[str | None, float, int] = (None, 0.0, 0)
    for cut in sorted(candidates):
        head = fold_word(line[:cut])
        if not head:
            continue
        for name, label in _FOLDED_LABELS.items():
            score = _ratio_from(head, label, max(best[1], LABEL_MATCH))
            if score > best[1]:
                best = (name, score, cut)
    name, score, cut = best
    if score < LABEL_MATCH:
        return None, score, line
    return name, score, line[cut:].lstrip(" :;.,'`~_")


def is_notes_label(line: str) -> bool:
    head = re.split(r"[:;.]", line, maxsplit=1)[0]
    return bool(head.strip()) and close(head, NOTES_LABEL, LABEL_MATCH)


# Typed parsers. Each returns (value, repaired) or raises Unreadable.


def parse_id(raw: str, letters: str, digits: int, canonical: str) -> tuple[str, bool]:
    s = JUNK.sub("", raw)
    if s[len(letters) - 1 : len(letters) + 1].lower() == "rn":  # m read as rn
        s = s[: len(letters) - 1] + "M" + s[len(letters) + 1 :]
    if len(s) != len(letters) + digits:
        raise Unreadable(raw)
    for ch, want in zip(s[: len(letters)], letters, strict=True):
        if ch.upper() != want and want not in LETTER_FOLD.get(ch, ""):
            raise Unreadable(raw)
    number = s[len(letters) :].translate(DIGIT_FOLD)
    if not number.isascii() or not number.isdigit():
        raise Unreadable(raw)
    value = canonical.format(number)
    return value, value != raw.strip()


def parse_member_id(raw: str) -> tuple[str, bool]:
    return parse_id(raw, "SYNM", 6, "SYN-M-{}")


def parse_provider_id(raw: str) -> tuple[str, bool]:
    return parse_id(raw, "SYNP", 4, "SYN-P-{}")


def parse_procedure_code(raw: str) -> tuple[str, bool]:
    return parse_id(raw, "PX", 4, "PX-{}")


def parse_diagnosis_code(raw: str) -> tuple[str, bool]:
    return parse_id(raw, "DX", 3, "DX-{}")


_MONTH_FOLD = str.maketrans({"1": "l", "0": "o", "5": "s", "8": "b"})
_MONTHS = {m.lower(): i for i, m in enumerate(MONTHS, start=1)}


def parse_date(raw: str) -> tuple[date, bool]:
    """ISO, US month/day/year, or day, month name and year. A slash date whose first part cannot
    be a month is refused rather than read the other way round."""
    # Dates are written with -, / or spaces, so a dot, comma or tick inside one is a stray mark.
    s = re.sub(r"[\s'`.,]", "", raw)
    named = re.fullmatch(r"([0-9OolISBZbgq|]{1,2})([A-Za-z0-9]{3})([0-9OolISBZbgq|]{4})", s)
    try:
        if named and re.search(r"[A-Za-z]{2}", named.group(2)):
            month = _MONTHS.get(named.group(2).translate(_MONTH_FOLD).lower())
            if month is None:
                raise Unreadable(raw)
            day, year = (int(g.translate(DIGIT_FOLD)) for g in (named.group(1), named.group(3)))
            value = date(year, month, day)
            return value, f"{day} {MONTHS[month - 1]} {year}" != raw.strip()
        folded = s.translate(DIGIT_FOLD)
        if m := re.fullmatch(r"(\d{4})[-~_.]?(\d{2})[-~_.]?(\d{2})", folded):
            value = date(int(m[1]), int(m[2]), int(m[3]))
            return value, value.isoformat() != raw.strip()
        if m := re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", folded):
            if int(m[1]) > 12:
                raise Unreadable(raw)
            value = date(int(m[3]), int(m[1]), int(m[2]))
            return value, f"{value.month:02d}/{value.day:02d}/{value.year}" != raw.strip()
    except ValueError as exc:  # no such calendar date, or a non-digit that survived folding
        raise Unreadable(raw) from exc
    raise Unreadable(raw)


def parse_cost(raw: str) -> tuple[int, bool]:
    """Whole amounts written as 38,000, 38000, $38,000.00 or USD 38,000. A dot followed by three
    digits (38.000) could be a thousands separator or a decimal point, so it is refused."""
    s = re.sub(r"[\s'`]", "", raw)
    if s[:3].upper().translate(str.maketrans("50", "SD")) in ("USD", "UDS"):
        s = s[3:]
    elif s.startswith("$"):
        s = s[1:]
    folded = s.translate(DIGIT_FOLD)
    if not folded.isascii():
        raise Unreadable(raw)
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.00)?|\d+(?:\.00)?", folded):
        value = int(folded.replace(",", "").removesuffix(".00"))
        return value, folded != s or s != raw.strip().lstrip("$").removeprefix("USD ")
    raise Unreadable(raw)


def parse_urgency(raw: str) -> tuple[str, bool]:
    scores = sorted(((similarity(raw, w), w) for w in ("routine", "urgent")), reverse=True)
    (best, word), (second, _) = scores
    if best < WORD_MATCH or best - second < 0.2:
        raise Unreadable(raw)
    return word, word != raw.strip()


def parse_name(raw: str) -> tuple[str, bool]:
    value = " ".join(raw.split()).strip(".,'`")
    if len(fold_word(value)) < 3:
        raise Unreadable(raw)
    return value, value != raw


PARSERS = {
    "member_id": parse_member_id,
    "member_name": parse_name,
    "dob": parse_date,
    "provider_id": parse_provider_id,
    "procedure_code": parse_procedure_code,
    "diagnosis_code": parse_diagnosis_code,
    "requested_date": parse_date,
    "urgency": parse_urgency,
    "cost_estimate": parse_cost,
}


def _read_field(name: str, raws: list[str]) -> Field:
    if not raws:
        return Field(name, None, MISSING)
    readings = []
    for raw in raws:
        try:
            readings.append((*PARSERS[name](raw), raw))
        except Unreadable:
            readings.append((None, False, raw))
    values = {r[0] for r in readings}
    if len(raws) > 1 and len(values) > 1:
        return Field(name, None, CONFLICT, " | ".join(raws))
    value, repaired, raw = readings[0]
    if value is None:
        return Field(name, None, UNREADABLE, raw)
    return Field(name, value, REPAIRED if repaired else OK, raw)


def _read_received(lines: list[str]) -> date | None:
    """The receiving fax machine's date stamp: the first ISO date on a "FAX RECEIVED" line."""
    for line in lines[:3]:
        compact = re.sub(r"[\s'`,]", "", line)
        if not close(compact[:11], "FAXRECEIVED", LABEL_MATCH):
            continue
        # A fax machine stamps the current date, so the year is this century. Without that
        # rule the D of RECEIVED, folded to 0, read a stamp missing its first digit as year 26.
        folded = compact[8:].translate(DIGIT_FOLD)
        for found in re.finditer(r"(?=(\d{4})[-~_.](\d{2})[-~_.](\d{2}))", folded):
            try:
                stamp = date(int(found[1]), int(found[2]), int(found[3]))
            except ValueError:
                continue
            if 2000 <= stamp.year < 2100:
                return stamp
        return None
    return None


# The note: duration of conservative therapy and whether documents are attached.

_NUMBERISH = re.compile(r"^[0-9OolISBZbgq|]+$")


def read_therapy_days(note: str) -> Field:
    """Days of conservative or step therapy stated in the note, or 0 for "No prior ...".

    The generator writes the duration once, in days, in weeks, or as "42 days (6 weeks)". When
    both units are present they must agree. A duration word whose number cannot be read is
    unreadable, never zero.
    """
    tokens = [t.strip("().,;:'`") for t in note.split()]
    found: list[int] = []
    unreadable = False
    for i, tok in enumerate(tokens):
        unit = _unit(tok)
        if unit is None and i + 1 < len(tokens) and len(tok) < 4 and tok.isalpha():
            unit = _unit(tok + tokens[i + 1])  # a space read inside the word: "da ys"
        if unit is None or i == 0:
            continue
        # A space read inside a number splits it: join the digit-like tokens before the unit.
        j = i
        while j > 0 and i - j < 3 and _NUMBERISH.match(tokens[j - 1]):
            j -= 1
        digits = "".join(tokens[j:i]).translate(DIGIT_FOLD)
        if not digits.isdigit():
            unreadable = True
            continue
        found.append(int(digits) * unit)
    none_prior = fold_word("No prior") in fold_word(note)
    if unreadable:
        return Field("therapy_days", None, UNREADABLE)
    if none_prior and not found:
        return Field("therapy_days", 0, OK)
    if not found:
        return Field("therapy_days", None, MISSING)
    if none_prior or len(set(found)) > 1:
        return Field("therapy_days", None, CONFLICT)
    return Field("therapy_days", found[0], OK)


def _unit(token: str) -> int | None:
    if close(token, "weeks", WORD_MATCH):
        return 7
    if close(token, "days", WORD_MATCH):
        return 1
    return None


def _joined(words: list[str], n: int) -> list[str]:
    """Each word, and each run of up to n words joined, for words split by a misread space."""
    return ["".join(words[i : i + k]) for k in range(1, n + 1) for i in range(len(words))]


def read_documents(note: str) -> Field:
    """Whether the note says supporting documents are attached or to follow. Both or neither is
    unreadable."""
    words = [fold_word(w) for w in note.split()]
    attached = any(_ratio_from(w, "attached", 0.8) >= 0.8 for w in _joined(words, 2))
    to_follow = any(_ratio_from(w, "tofollow", 0.8) >= 0.8 for w in _joined(words, 3))
    if attached == to_follow:
        return Field("documents_complete", None, UNREADABLE)
    return Field("documents_complete", attached, OK)


def read_form(text: str) -> Extraction:
    """Read the page. Checks against the directory and each other are added by `check`."""
    lines = [line for line in normalise(text).split("\n")]
    notes_at = next((i for i, line in enumerate(lines) if is_notes_label(line)), None)
    reasons = []
    if notes_at is None:
        reasons.append("layout_notes_missing")
        header, body = lines[: len(FIELDS) + 2], []
    else:
        header, body = lines[:notes_at], lines[notes_at + 1 :]
    raws: dict[str, list[str]] = {f: [] for f in FIELDS}
    for line in header:
        name, _, value = match_label(line)
        if name is not None:
            raws[name].append(value)
    fields = {name: _read_field(name, raws[name]) for name in FIELDS}
    for f in fields.values():
        if f.status in (MISSING, UNREADABLE, CONFLICT):
            reasons.append(f"{f.name}_{f.status}")
    note = " ".join(" ".join(body).split())
    therapy = read_therapy_days(note) if body else Field("therapy_days", None, MISSING)
    documents = read_documents(note) if body else Field("documents_complete", None, UNREADABLE)
    received = _read_received(lines)
    return Extraction(fields, received, therapy, documents, note, reasons)
