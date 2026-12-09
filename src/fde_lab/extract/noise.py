"""Damage text the way OCR damages a faxed page. Simulated.

This is a noise model I wrote, not the output of an OCR engine. It applies the failure modes that
OCR of faxed forms is known for, each with a probability per character or per line:

- look-alike characters (0 and O, 1 and l, 5 and S, 8 and B, rn and m), which typed repair can undo;
- one digit read as another (3 and 8, 1 and 7, 5 and 6, 0 read as 8), which nothing on the line
  can reveal;
- dropped characters, spaces inserted inside a token, stray marks, a colon read as `;` or `.` or
  lost, and whole lines lost.

The extractor is measured on a noise seed it was not developed on (see evaluate.py), but it was
developed against this model, so its results say how it handles these failure modes and nothing
about a real engine's error profile.
"""

from __future__ import annotations

import random
from dataclasses import dataclass

LOOKALIKE = {
    "0": "O",
    "O": "0",
    "o": "0",
    "1": "l",
    "l": "1",
    "I": "l",
    "5": "S",
    "S": "5",
    "8": "B",
    "B": "8",
    "2": "Z",
    "6": "b",
    "9": "g",
    "g": "9",
    "m": "rn",
    "e": "c",
    "-": "~",
}
DIGIT_SWAP = {"3": "8", "8": "3", "1": "7", "7": "1", "5": "6", "6": "5", "0": "8"}
STRAY = (".", ",", "'", "`")
SEPARATOR_MISREAD = (";", ".", "")


@dataclass(frozen=True)
class Noise:
    lookalike: float  # per eligible character
    digit_swap: float  # per digit
    drop: float  # per character
    space: float  # per character, a space inserted after it
    stray: float  # per character, a stray mark inserted after it
    separator: float  # per colon
    line_lost: float  # per line


LEVELS = {
    "clean": Noise(0, 0, 0, 0, 0, 0, 0),
    "light": Noise(0.01, 0.002, 0.002, 0.004, 0.002, 0.05, 0.0),
    "heavy": Noise(0.05, 0.01, 0.008, 0.015, 0.008, 0.25, 0.02),
}


def damage(text: str, level: str, rng: random.Random) -> str:
    noise = LEVELS[level]
    out = []
    for line in text.split("\n"):
        if line and rng.random() < noise.line_lost:
            continue
        out.append(_damage_line(line, noise, rng))
    return "\n".join(out)


def _damage_line(line: str, noise: Noise, rng: random.Random) -> str:
    chars = []
    for ch in line:
        if ch == ":" and rng.random() < noise.separator:
            chars.append(rng.choice(SEPARATOR_MISREAD))
            continue
        if rng.random() < noise.drop:
            continue
        if ch in DIGIT_SWAP and rng.random() < noise.digit_swap:
            ch = DIGIT_SWAP[ch]
        elif ch in LOOKALIKE and rng.random() < noise.lookalike:
            ch = LOOKALIKE[ch]
        chars.append(ch)
        if ch != " " and rng.random() < noise.space:
            chars.append(" ")
        if rng.random() < noise.stray:
            chars.append(rng.choice(STRAY))
    return "".join(chars)


def scan(text: str, level: str, noise_seed: str, request_id: str) -> str:
    """The simulated OCR text of one page. Deterministic in (level, noise_seed, request_id)."""
    return damage(text, level, random.Random(f"{noise_seed}:{level}:{request_id}"))
