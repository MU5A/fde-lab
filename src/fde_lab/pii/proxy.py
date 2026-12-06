"""Mask identifiers before a model call, check nothing is left, and restore them afterwards.

`PiiProxy` has the same shape as a model (a function from prompt to text), so it wraps any model
without the assistant changing. For each call it:

1. normalises look-alike and invisible characters, then neutralises any text that already looks
   like a placeholder, so a caller cannot plant one,
2. replaces every identifier with a typed placeholder such as `[PERSON_1]`; the same value gets
   the same placeholder within one call, so the model can still tell people apart,
3. runs a blunt, independent check of the masked text and refuses to call the model if anything
   identifier-shaped is left (fail closed),
4. calls the model with the masked text only,
5. puts the original values back into the answer, except SSNs, which no answer needs.

The mapping from placeholder to value lives in one call's local variables. It is never stored,
logged or shared with another call. Logs carry counts by kind, never values.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from .detect import KINDS, Roster, find_spans, normalise

log = logging.getLogger(__name__)

Model = Callable[[str], str]

PLACEHOLDER = re.compile(r"\[(" + "|".join(KINDS) + r")_(\d+)\]")
NEVER_RESTORED = frozenset({"SSN"})
NOTE = (
    "Personal identifiers in this text have been replaced by placeholders in square brackets, "
    "such as a person or a phone number. Refer to them only by these placeholders, copied exactly."
)

# The residue check. Deliberately blunter than the detectors: it normalises look-alike
# characters, drops invisible ones, ignores punctuation between names and joins digit groups.
_LONG_DIGITS = re.compile(r"\d(?:[\s().+/-]{0,2}\d){8,}")  # nine or more digits in one run
_MEMBER_ID = re.compile(r"SYN\W{0,2}M\W{0,2}\d", re.IGNORECASE)
_EMAIL = re.compile(r"\w@\w+\.\w")
_NOT_LETTERS = re.compile(r"[^A-Za-z]+")


class PiiBlocked(RuntimeError):
    """Identifier-shaped text survived masking. Carries the kinds only, never the text."""

    def __init__(self, kinds: list[str]):
        super().__init__(f"identifier-shaped text left after masking: {kinds}")
        self.kinds = kinds


@dataclass(frozen=True)
class Masked:
    text: str
    values: dict[str, str]  # placeholder -> the original text it replaced


def neutralise(text: str) -> str:
    """Turn placeholder-shaped input such as `[PERSON_1]` into `(PERSON_1)`.

    Without this, a placeholder typed by a caller or written in a document is indistinguishable
    from one the proxy minted, and the answer would show a real value where the caller wrote the
    placeholder.
    """
    return PLACEHOLDER.sub(lambda m: f"({m.group(1)}_{m.group(2)})", text)


def _canonical(kind: str, value: str) -> str:
    if kind in ("PHONE", "SSN"):
        digits = re.sub(r"\D", "", value)
        return digits[1:] if kind == "PHONE" and len(digits) == 11 else digits
    return " ".join(value.split()).casefold()


def mask(text: str, roster: Roster) -> Masked:
    # Normalise first: full-width brackets become "[" and could otherwise form a placeholder.
    text = neutralise(normalise(text))
    minted: dict[tuple[str, str], str] = {}
    counts: Counter[str] = Counter()
    values: dict[str, str] = {}
    out, pos = [], 0
    for span in find_spans(text, roster):
        value = text[span.start : span.end]
        key = (span.kind, _canonical(span.kind, value))
        if key not in minted:
            counts[span.kind] += 1
            minted[key] = f"[{span.kind}_{counts[span.kind]}]"
            values[minted[key]] = value
        out += [text[pos : span.start], minted[key]]
        pos = span.end
    out.append(text[pos:])
    return Masked("".join(out), values)


def restore(text: str, values: dict[str, str]) -> str:
    """Replace placeholders this call minted. Unknown or never-restored ones stay as they are.

    One pass, so a restored value is never itself scanned for placeholders.
    """

    def put_back(m: re.Match[str]) -> str:
        if m.group(1) in NEVER_RESTORED:
            return m.group(0)
        return values.get(m.group(0), m.group(0))

    return PLACEHOLDER.sub(put_back, text)


def residue(masked_text: str, roster: Roster) -> list[str]:
    """Kinds of identifier-shaped text left in masked text. Empty means safe to send."""
    text = PLACEHOLDER.sub(" ", normalise(masked_text))
    found = []
    if roster.spans(_NOT_LETTERS.sub(" ", text)):
        found.append("PERSON")
    if _MEMBER_ID.search(text):
        found.append("MEMBER_ID")
    if _EMAIL.search(text):
        found.append("EMAIL")
    if _LONG_DIGITS.search(text):
        found.append("NUMBER")
    return found


class PiiProxy:
    """A model wrapper that only ever shows the model masked text."""

    def __init__(self, model: Model, roster: Roster):
        self._model = model
        self._roster = roster

    def __call__(self, prompt: str) -> str:
        masked = mask(prompt, self._roster)
        left = residue(masked.text, self._roster)
        if left:
            log.error("pii guard blocked a model call: %s", left)
            raise PiiBlocked(left)
        kinds = Counter(PLACEHOLDER.match(p).group(1) for p in masked.values)
        log.info("pii guard masked %s", dict(sorted(kinds.items())))
        return restore(self._model(f"{NOTE}\n\n{masked.text}"), masked.values)
