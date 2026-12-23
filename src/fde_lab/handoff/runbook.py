"""Read the runbook: its entries, the codes each one answers, and the commands to run.

The Markdown file is the only copy. The operations page, the command line and the chaos test all
read it, so a command that a person would type is the command the test runs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path

PATH = Path(__file__).with_name("runbook.md")
HEADING = re.compile(r"^### ([a-z][a-z-]*): (.+)$")
CODE = re.compile(r"`([a-z0-9_]+)`")


@dataclass(frozen=True)
class Entry:
    id: str
    title: str
    codes: tuple[str, ...]
    commands: str  # every bash block of the entry, in order
    text: str


def parse(markdown: str) -> list[Entry]:
    entries: list[Entry] = []
    seen: set[str] = set()
    for block in re.split(r"(?m)^(?=#{2,3} )", markdown):
        first, _, body = block.partition("\n")
        match = HEADING.match(first)
        if match is None:
            continue
        shows = [line for line in body.splitlines() if line.startswith("Shows as: ")]
        codes = tuple(CODE.findall(shows[0])) if shows else ()
        repeated = seen & {match[1], *codes}
        if repeated:
            raise ValueError(f"two entries answer to {sorted(repeated)}")
        seen |= {match[1], *codes}
        commands = "\n".join(re.findall(r"(?ms)^```bash\n(.*?)\n```$", body))
        entries.append(Entry(match[1], match[2], codes, commands, block.strip()))
    return entries


@cache
def entries() -> tuple[Entry, ...]:
    return tuple(parse(PATH.read_text(encoding="utf-8")))


def find(code: str) -> Entry | None:
    """The entry for an entry's own id, a signal's name or an error code."""
    return next((e for e in entries() if code == e.id or code in e.codes), None)
