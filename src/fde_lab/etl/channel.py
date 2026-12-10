"""How the files reach the loader, with the faults of a real transfer job. **Simulated.**

`in_order` delivers every night's file once, in order. `faulty` delivers the same history the way
a nightly transfer goes wrong in practice, on a fixed schedule so every number is reproducible:

| Night's file | What happens |
|---|---|
| 3 | delivered twice |
| 4 | the platform wrote six bad rows (control totals computed on what it wrote) |
| 5 and 6 | 6 arrives before 5 |
| 7 | cut off at 60 percent of its bytes, then sent again in full after 8 |
| 9 | has a byte-order mark and Windows line endings |
| 10 | a platform upgrade renamed a column; sent again with the contract header after 11 |

Each damage is a fault seen at customers; the schedule and the proportions are mine.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from .source import Change, Night, file_name, write_extract


@dataclass(frozen=True)
class Delivery:
    name: str
    data: bytes
    label: str


def _file(night: Night) -> bytes:
    return write_extract(night.seq, night.changes)


def in_order(nights: list[Night]) -> list[Delivery]:
    return [Delivery(file_name(n.seq), _file(n), "on time") for n in nights]


# The six bad rows on night 4: which field the platform wrote wrong, and what it wrote.
BAD_ROWS = (
    ("requested_date", "2026-02-30"),
    ("member_id", "SYN-M-999999"),
    ("request_id", "SYN-R-12"),
    ("region", "nort"),
    ("cost_estimate", "-1"),
    ("status", "closed"),
)


def damage_rows(changes: tuple[Change, ...]) -> tuple[Change, ...]:
    """The first six upsert rows of a file, each with one field written wrong."""
    out, bad = list(changes), iter(BAD_ROWS)
    for i, change in enumerate(out):
        if change.op != "U":
            continue
        spec = next(bad, None)
        if spec is None:
            break
        column, value = spec
        if column == "request_id":
            out[i] = replace(change, request_id=value)
        else:
            out[i] = replace(change, record={**change.record, column: value})
    return tuple(out)


def _totals_of(changes) -> tuple[int, int]:
    """The sender's control totals over what it wrote, bad values included."""
    return len(changes), sum(int(c.record["cost_estimate"]) for c in changes if c.op == "U")


def faulty(nights: list[Night]) -> list[Delivery]:
    by_seq = {n.seq: n for n in nights}
    files = {seq: _file(n) for seq, n in by_seq.items()}
    bad = damage_rows(by_seq[4].changes)
    files[4] = write_extract(4, bad, totals=_totals_of(bad))
    crlf = files[9].replace(b"\n", b"\r\n")
    header, rest = files[10].split(b"\n", 1)
    drifted = header.replace(b"cost_estimate", b"est_cost") + b"\n" + rest

    def d(seq: int, data: bytes, label: str) -> Delivery:
        return Delivery(file_name(seq), data, label)

    schedule = [d(1, files[1], "on time"), d(2, files[2], "on time")]
    schedule += [d(3, files[3], "on time"), d(3, files[3], "delivered again")]
    schedule += [d(4, files[4], "six bad rows")]
    schedule += [d(6, files[6], "early"), d(5, files[5], "late")]
    schedule += [d(7, files[7][: len(files[7]) * 6 // 10], "cut off")]
    schedule += [d(8, files[8], "on time"), d(7, files[7], "sent again in full")]
    schedule += [d(9, b"\xef\xbb\xbf" + crlf, "byte-order mark and CRLF")]
    schedule += [d(10, drifted, "renamed column"), d(11, files[11], "on time")]
    schedule += [d(10, files[10], "sent again with the contract header")]
    return schedule
