"""Find identifiers in text.

Two kinds of detector:

- **Patterns** for identifiers with a fixed shape: member ids, SSNs, phone numbers and emails.
- **A roster** for names. A name has no shape, so the customer's own directory (members and staff)
  is the list of names to find. A context rule also catches one or two capitalised words after
  "Patient", "Mr", "Mrs", "Ms" or "Dr", for names the roster does not hold.

Spans that overlap are merged into one span covering all of them, named after the longest: an
email that contains a name is masked once, as an email. Keeping only the longest span, as the first
version did, left the uncovered part of a shorter one in the text.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

KINDS = ("PERSON", "MEMBER_ID", "SSN", "PHONE", "EMAIL")

MEMBER_ID = re.compile(r"\bSYN-M-\d{6}\b")
EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# 123-45-6789, 123 45 6789 or 123456789. Not inside a longer token such as an id or a date.
SSN = re.compile(r"(?<![\w-])\d{3}([- ]?)\d{2}\1\d{4}(?![\w-])")
# +1-202-555-0123, (202) 555-0123, 202.555.0123, 2025550123 and close variants.
PHONE = re.compile(
    r"(?<![\w+])(?:\+?1[\s.-]?)?(?:\(\d{3}\)\s?|\d{3}[\s.-]?)\d{3}[\s.-]?\d{4}(?![\w-])"
)
WORD = re.compile(r"[A-Za-z]+(?:['-][A-Za-z]+)*")
_SURNAME_FIRST = re.compile(r"[ \t]*,[ \t]*")
HONORIFIC = re.compile(
    r"\b(?:(?:Mr|Mrs|Ms|Dr)\.?|[Pp]atient)[ \t]+([A-Z][a-z]+(?:[ \t]+[A-Z][a-z]+)?)\b"
)

PATTERNS = (("MEMBER_ID", MEMBER_ID), ("EMAIL", EMAIL), ("SSN", SSN), ("PHONE", PHONE))


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    kind: str

    def __len__(self) -> int:
        return self.end - self.start


def normalise(text: str) -> str:
    """Fold look-alike characters (NFKC) and drop invisible format characters.

    Without this, a zero-width space inside a name or full-width letters hide it from the
    detectors. Found by an HTTP test: after "Patient", the title rule masked the first half of a
    split given name and the surname went to the model.
    """
    text = unicodedata.normalize("NFKC", text)
    return "".join(c for c in text if unicodedata.category(c) != "Cf")


def _key(given: str, family: str) -> str:
    return f"{given.casefold()} {family.casefold()}"


class Roster:
    """Full names from the customer's directory. Matching ignores case and spacing.

    Only full names are matched. A given or family name on its own is not, because single names
    collide with ordinary words ("Grace", "Park", "Victor") and the cost of a false match is a
    useless prompt. Missing a bare surname is a recorded limit, not an accident.
    """

    def __init__(self, full_names: Iterable[str]):
        self._names: set[str] = set()
        for name in full_names:
            parts = WORD.findall(name)
            if len(parts) >= 2:
                self._names.add(_key(parts[0], parts[-1]))

    def __len__(self) -> int:
        return len(self._names)

    def __contains__(self, name: str) -> bool:
        parts = WORD.findall(name)
        return len(parts) >= 2 and _key(parts[0], parts[-1]) in self._names

    @classmethod
    def from_dataset(cls, members: Iterable[dict], users: Iterable[dict] = ()) -> Roster:
        return cls([m["name"] for m in members] + [u["display_name"] for u in users])

    def spans(self, text: str) -> list[Span]:
        """Full names written "Given Family" or "Family, Given", in any case or spacing."""
        words = list(WORD.finditer(text))
        found = []
        for first, second in zip(words, words[1:], strict=False):
            gap = text[first.end() : second.start()]
            # "Okafor's" is one word to WORD, which keeps apostrophes for names like O'Brien.
            last = second.group()
            end = second.end()
            if last.casefold().endswith("'s"):
                last, end = last[:-2], end - 2
            if gap.isspace() and _key(first.group(), last) in self._names:
                found.append(Span(first.start(), end, "PERSON"))
            elif _SURNAME_FIRST.fullmatch(gap) and _key(last, first.group()) in self._names:
                found.append(Span(first.start(), end, "PERSON"))
        return found


def find_spans(text: str, roster: Roster) -> list[Span]:
    """Every identifier in `text`, as non-overlapping spans in order. Longest span wins."""
    candidates = [
        Span(m.start(), m.end(), kind) for kind, rx in PATTERNS for m in rx.finditer(text)
    ]
    candidates += roster.spans(text)
    candidates += [Span(m.start(1), m.end(1), "PERSON") for m in HONORIFIC.finditer(text)]
    merged: list[tuple[Span, Span]] = []  # (union so far, longest member)
    for span in sorted(candidates, key=lambda s: (s.start, -len(s))):
        if merged and span.start < merged[-1][0].end:
            union, longest = merged[-1]
            longest = span if len(span) > len(longest) else longest
            merged[-1] = (Span(union.start, max(union.end, span.end), longest.kind), longest)
        else:
            merged.append((span, span))
    return [Span(u.start, u.end, longest.kind) for u, longest in merged]
