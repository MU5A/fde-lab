"""A negative control: the loader this module replaces. **Not for use.**

It is what a first version of a nightly load often is, and it is written fairly: it reads the
file as UTF-8 with or without a byte-order mark, skips the trailer and rows with no id, and keeps
the vector side in step by writing both sides for every row, deletes included. What it lacks is
everything the real loader checks: no control totals, no ledger of loaded files, no header
contract, no row checks and no versions. Rows are applied in the order files arrive, and the last
writer wins.

The evaluation runs it over the same deliveries as the real loader, so the difference between
the two is measured rather than asserted.
"""

from __future__ import annotations

import csv
import io

from .source import TRAILER


class NaiveStore:
    def __init__(self) -> None:
        self.records: dict[str, dict[str, str]] = {}
        self.vector_regions: dict[str, str | None] = {}

    def load(self, name: str, data: bytes) -> None:
        text = data.decode("utf-8-sig", errors="replace")
        for row in csv.DictReader(io.StringIO(text, newline="")):
            rid = row.get("request_id")
            if not rid or rid == TRAILER:
                continue
            if row.get("op") == "D":
                self.records.pop(rid, None)
                self.vector_regions.pop(rid, None)
            else:
                self.records[rid] = row
                self.vector_regions[rid] = row.get("region")
