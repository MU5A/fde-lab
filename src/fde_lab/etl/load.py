"""Load one extract file into the relational side of the hybrid store.

A file is refused whole, and nothing from it is written, when any of these fails: its name, its
bytes not already loaded under another sequence, UTF-8, CSV, the header against the contract,
the trailer and its sequence, and the sender's control totals. A refused file is recorded with a
reason code and can be sent again.

A file that passes is applied in one transaction. Each row is checked on its own, and a bad row
goes to quarantine with a reason code, never with its values. A good row is applied only when its
version is newer than the stored one, so the order in which files arrive does not matter, a file
loaded twice changes nothing, and a withdrawal is never undone by an older row that arrives late.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

from fde_lab.datagen.pools import REGIONS
from fde_lab.datagen.reference import DIAGNOSES, PROCEDURES

from .source import COLUMNS, FIELDS, STATUSES, TRAILER
from .store import RelationalStore, content_hash

# ASCII only: without it, \d also matches full-width and other digits, which int() accepts.
NAME = re.compile(r"ACME_PREAUTH_(\d{5})\.csv", re.ASCII)
REQUEST_ID = re.compile(r"SYN-R-\d{6}", re.ASCII)
INTEGER = re.compile(r"-?\d+", re.ASCII)
POSITIVE = re.compile(r"[1-9]\d{0,8}", re.ASCII)
BOM = b"\xef\xbb\xbf"

LOADED, DUPLICATE, REFUSED = "loaded", "already_loaded", "refused"

Fault = Callable[[str], None]


def _no_fault(point: str) -> None:
    return None


@dataclass(frozen=True)
class Directory:
    """What a row is checked against: the member and provider directories and the catalogue."""

    members: frozenset[str]
    providers: frozenset[str]
    diagnoses: dict[str, frozenset[str]]

    @classmethod
    def from_dataset(cls, data: dict) -> Directory:
        return cls(
            frozenset(m["member_id"] for m in data["members"]),
            frozenset(p["provider_id"] for p in data["providers"]),
            {p.code: frozenset(dx for dx, _ in DIAGNOSES[p.code]) for p in PROCEDURES},
        )


@dataclass
class FileResult:
    name: str
    status: str
    reason: str | None = None
    seq: int | None = None
    rows: int = 0
    applied: int = 0
    stale: int = 0
    quarantined: dict[str, int] = field(default_factory=dict)


def _valid_date(text: str) -> bool:
    try:
        return date.fromisoformat(text).isoformat() == text
    except ValueError:
        return False


def check_row(row: dict[str, str], directory: Directory) -> str | None:
    """The first reason a row cannot be applied, or None. Reasons are codes, never values."""
    if not REQUEST_ID.fullmatch(row["request_id"]):
        return "request_id_malformed"
    if not POSITIVE.fullmatch(row["version"]):
        return "version_invalid"
    if row["op"] == "D":
        return None
    if row["op"] != "U":
        return "op_unknown"
    if row["member_id"] not in directory.members:
        return "member_unknown"
    if row["region"] not in REGIONS:
        return "region_unknown"
    if row["provider_id"] not in directory.providers:
        return "provider_unknown"
    if row["procedure_code"] not in directory.diagnoses:
        return "procedure_unknown"
    if row["diagnosis_code"] not in directory.diagnoses[row["procedure_code"]]:
        return "diagnosis_not_for_procedure"
    if row["urgency"] not in ("routine", "urgent"):
        return "urgency_invalid"
    if not _valid_date(row["requested_date"]):
        return "date_invalid"
    if not POSITIVE.fullmatch(row["cost_estimate"]):
        return "cost_invalid"
    if row["status"] not in STATUSES:
        return "status_invalid"
    if not row["note"].strip():
        return "note_missing"
    return None


def _record(row: dict[str, str]) -> dict:
    record = {k: row[k] for k in FIELDS}
    record["cost_estimate"] = int(record["cost_estimate"])
    return record


def parse(name: str, data: bytes) -> tuple[int, list[dict[str, str]], list[str]]:
    """File-level checks. Returns (seq, rows keyed by column, trailer) or raises Refused."""
    m = NAME.fullmatch(name)
    if not m:
        raise Refused("name_invalid")
    seq = int(m.group(1))
    if data.startswith(BOM):
        data = data[len(BOM) :]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("not_utf8") from None
    try:
        lines = list(csv.reader(io.StringIO(text, newline=""), strict=True))
    except csv.Error:
        raise Refused("malformed_csv") from None
    if not lines or tuple(lines[0]) != COLUMNS:
        raise Refused("schema_mismatch")
    if len(lines) < 2 or len(lines[-1]) != 4 or lines[-1][0] != TRAILER:
        raise Refused("trailer_missing")
    trailer, body = lines[-1], lines[1:-1]
    if any(line and line[0] == TRAILER for line in body):
        raise Refused("trailer_not_last")
    if trailer[1] != f"{seq:05d}":
        raise Refused("trailer_sequence_mismatch")
    if not (INTEGER.fullmatch(trailer[2]) and INTEGER.fullmatch(trailer[3])):
        raise Refused("trailer_unreadable")
    count, cost_sum = int(trailer[2]), int(trailer[3])
    # A row with the wrong number of columns means the structure is broken (a lost quote, an
    # unquoted comma), so no row of the file can be trusted to hold what its column says.
    if any(len(line) != len(COLUMNS) for line in body):
        raise Refused("row_width")
    rows = [dict(zip(COLUMNS, line, strict=True)) for line in body]
    upserts = [r for r in rows if r["op"] == "U"]
    if any(not INTEGER.fullmatch(r["cost_estimate"]) for r in upserts):
        raise Refused("control_totals_unverifiable")
    if count != len(body) or cost_sum != sum(int(r["cost_estimate"]) for r in upserts):
        raise Refused("control_totals_mismatch")
    return seq, rows, trailer


class Refused(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def load_file(
    store: RelationalStore,
    name: str,
    data: bytes,
    directory: Directory,
    *,
    fault: Fault = _no_fault,
) -> FileResult:
    sha = hashlib.sha256(data).hexdigest()
    with store.transaction() as conn:
        known = conn.execute("SELECT seq, sha256 FROM files WHERE sha256 = ?", (sha,)).fetchone()
        if known is not None:
            return FileResult(name, DUPLICATE, seq=known["seq"])
        try:
            seq, rows, _ = parse(name, data)
            if conn.execute("SELECT 1 FROM files WHERE seq = ?", (seq,)).fetchone():
                raise Refused("sequence_reused")
        except Refused as exc:
            conn.execute(
                "INSERT INTO refusals (name, sha256, reason) VALUES (?, ?, ?)",
                (name, sha, exc.reason),
            )
            return FileResult(name, REFUSED, exc.reason)

        result = FileResult(name, LOADED, seq=seq, rows=len(rows))
        good = []
        for line, row in enumerate(rows, start=2):
            reason = check_row(row, directory)
            if reason is None:
                good.append((row["request_id"], int(row["version"]), line, row))
                continue
            rid, version = row["request_id"], row["version"]
            _quarantine(
                conn,
                seq,
                line,
                rid if REQUEST_ID.fullmatch(rid) else None,
                int(version) if POSITIVE.fullmatch(version) else None,
                reason,
                result,
            )
        # Apply each record's rows in version order, whatever order the file has them in.
        for rid, version, line, row in sorted(good, key=lambda g: (g[0], g[1])):
            record = None if row["op"] == "D" else _record(row)
            digest = content_hash(record)
            stored = conn.execute(
                "SELECT version, content_hash FROM records WHERE request_id = ?", (rid,)
            ).fetchone()
            if stored is not None and version < stored["version"]:
                result.stale += 1
                continue
            if stored is not None and version == stored["version"]:
                if digest == stored["content_hash"]:
                    result.stale += 1
                else:
                    _quarantine(conn, seq, line, rid, version, "version_conflict", result)
                continue
            _apply(conn, rid, version, record, digest, seq)
            result.applied += 1
        conn.execute(
            "INSERT INTO files (seq, name, sha256, rows, applied, stale, quarantined)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                seq,
                name,
                sha,
                result.rows,
                result.applied,
                result.stale,
                sum(result.quarantined.values()),
            ),
        )
        fault("load.before_commit")
    return result


def _quarantine(conn, seq, line, rid, version, reason, result: FileResult) -> None:
    conn.execute(
        "INSERT INTO quarantine (file_seq, line, request_id, version, reason)"
        " VALUES (?, ?, ?, ?, ?)",
        (seq, line, rid, version, reason),
    )
    result.quarantined[reason] = result.quarantined.get(reason, 0) + 1


def _apply(conn, rid: str, version: int, record: dict | None, digest: str, seq: int) -> None:
    values = record or dict.fromkeys(FIELDS)
    conn.execute(
        "INSERT INTO records (request_id, version, deleted, content_hash, file_seq, "
        + ", ".join(FIELDS)
        + ") VALUES (?, ?, ?, ?, ?, "
        + ", ".join("?" for _ in FIELDS)
        + ") ON CONFLICT (request_id) DO UPDATE SET version = excluded.version,"
        " deleted = excluded.deleted, content_hash = excluded.content_hash,"
        " file_seq = excluded.file_seq, " + ", ".join(f"{f} = excluded.{f}" for f in FIELDS),
        (rid, version, int(record is None), digest, seq, *(values[f] for f in FIELDS)),
    )
    conn.execute("INSERT INTO changes (request_id, version) VALUES (?, ?)", (rid, version))
