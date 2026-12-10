"""Keep the vector side in step with the relational side, by following the change log.

`sync` reads change-log rows after the vector side's cursor, looks up each changed record's
current state on the relational side, and writes or removes its vector. The vectors and the new
cursor are committed in one transaction on the vector side. A process killed before that commit
leaves the old cursor, so the restart applies the same changes again, which is harmless: writing a
record's current state twice gives the same row.

The note is masked with the Day 5 masker before it is embedded or stored, so the vector side holds
no names, member ids, phone numbers, SSNs or emails. If the Day 5 residue check finds anything
identifier-shaped left after masking, the record gets no vector and is listed as held, at that
version, for a person to look at. Nothing unmasked is ever written to the vector side.

`cursor_first=True` is the ordering this module must not use: it commits the cursor and then
writes the vectors in a second transaction. It exists so the crash drill can show what a kill
between the two loses, and that the reconciliation finds it.
"""

from __future__ import annotations

from collections.abc import Callable

from fde_lab.pii.detect import Roster
from fde_lab.pii.proxy import mask, residue

from .embed import EMBEDDER, embed, to_blob
from .store import RelationalStore, VectorStore

BATCH = 250

Fault = Callable[[str], None]


def _no_fault(point: str) -> None:
    return None


def masked_text(record: dict, roster: Roster) -> tuple[str, list[str]]:
    """The text the vector side stores for a record, and any residue kinds left in it."""
    text = mask(record["note"], roster).text
    return text, residue(text, roster)


def write_vector(conn, record: dict, roster: Roster) -> str:
    """Bring one record's vector row to the record's current state. Returns what it did."""
    rid = record["request_id"]
    if record["deleted"]:
        conn.execute("DELETE FROM vectors WHERE request_id = ?", (rid,))
        conn.execute("DELETE FROM held WHERE request_id = ?", (rid,))
        return "deleted"
    text, left = masked_text(record, roster)
    if left:
        conn.execute("DELETE FROM vectors WHERE request_id = ?", (rid,))
        conn.execute(
            "INSERT INTO held (request_id, version, reason) VALUES (?, ?, 'pii_residue')"
            " ON CONFLICT (request_id) DO UPDATE SET version = excluded.version",
            (rid, record["version"]),
        )
        return "held"
    conn.execute("DELETE FROM held WHERE request_id = ?", (rid,))
    conn.execute(
        "INSERT INTO vectors (request_id, version, region, procedure_code, status, content_hash,"
        " embedder, text, vec) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (request_id) DO UPDATE SET version = excluded.version,"
        " region = excluded.region, procedure_code = excluded.procedure_code,"
        " status = excluded.status, content_hash = excluded.content_hash,"
        " embedder = excluded.embedder, text = excluded.text, vec = excluded.vec",
        (
            rid,
            record["version"],
            record["region"],
            record["procedure_code"],
            record["status"],
            record["content_hash"],
            EMBEDDER,
            text,
            to_blob(embed(text)),
        ),
    )
    return "written"


def sync(
    relational: RelationalStore,
    vectors: VectorStore,
    roster: Roster,
    *,
    batch: int = BATCH,
    fault: Fault = _no_fault,
    cursor_first: bool = False,
) -> int:
    """Apply every change after the cursor. Returns the number of change-log rows applied."""
    applied = 0
    while True:
        cursor = vectors.cursor()
        with relational.reading() as conn:
            conn.execute("BEGIN")  # one snapshot for the change rows and the records they name
            changes = conn.execute(
                "SELECT seq, request_id FROM changes WHERE seq > ? ORDER BY seq LIMIT ?",
                (cursor, batch),
            ).fetchall()
            ids = sorted({c["request_id"] for c in changes})
            records = [
                dict(r)
                for r in conn.execute(
                    f"SELECT * FROM records WHERE request_id IN ({','.join('?' * len(ids))})",
                    ids,
                )
            ]
            conn.execute("COMMIT")
        if not changes:
            return applied
        last = changes[-1]["seq"]
        if cursor_first:
            with vectors.transaction() as conn:
                conn.execute("UPDATE cursor SET seq = ?", (last,))
            fault("index.between_cursor_and_vectors")
        with vectors.transaction() as conn:
            for record in records:
                write_vector(conn, record, roster)
            if not cursor_first:
                conn.execute("UPDATE cursor SET seq = ?", (last,))
            fault("index.before_commit")
        applied += len(changes)
