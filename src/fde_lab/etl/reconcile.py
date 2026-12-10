"""Compare the two sides of the hybrid store, record by record, and repair what can be repaired.

The sync is designed to keep the sides in step, and this module does not assume it did. It reads
both sides and reports every way they can disagree:

| Code | Meaning |
|---|---|
| `vector_missing` | a live record with no vector and not held |
| `vector_orphan` | a vector for a record that was withdrawn or never existed |
| `vector_stale` | a vector built from another version or content of the record |
| `vector_metadata_drift` | the region, procedure or status the search filters on differs |
| `vector_embedder` | a vector from another embedder, which shares no space with this one |
| `vector_text_mismatch` | stored text that is not the masked note of the current record |
| `vector_corrupt` | a vector that is not the embedding of its own stored text |
| `pii_in_index` | identifier-shaped text in the vector side |
| `held_for_pii` | a live record held back because masking left something; a person looks |
| `record_tampered` | a relational row whose content no longer matches its own hash |
| `record_behind_source` | a newer version of the record reached us and is in quarantine |
| `index_behind` | the cursor is behind the change log, so the sync has work left |
| `extract_missing` | a sequence number below the highest loaded one that never loaded |

Problems carry a code and a request id or a sequence number, never a value from a record.
`repair` rebuilds the vector of every record named by a vector problem from the relational
side. It cannot repair a tampered record, a record behind the source or a missing extract: those
need the source.
"""

from __future__ import annotations

from dataclasses import dataclass

from fde_lab.pii.detect import Roster
from fde_lab.pii.proxy import residue

from .embed import DIMENSIONS, EMBEDDER, embed, from_blob
from .index import masked_text, write_vector
from .source import FIELDS
from .store import RelationalStore, VectorStore, content_hash

VECTOR_PROBLEMS = frozenset(
    {
        "vector_missing",
        "vector_orphan",
        "vector_stale",
        "vector_metadata_drift",
        "vector_embedder",
        "vector_text_mismatch",
        "vector_corrupt",
        "pii_in_index",
    }
)


@dataclass(frozen=True, order=True)
class Problem:
    code: str
    request_id: str | None = None
    seq: int | None = None


def _vector_ok(blob: bytes, text: str) -> bool:
    if len(blob) != 4 * DIMENSIONS:
        return False
    return from_blob(blob).tobytes() == embed(text).tobytes()


def reconcile(relational: RelationalStore, vectors: VectorStore, roster: Roster) -> list[Problem]:
    problems: set[Problem] = set()
    records = relational.records()
    with vectors.reading() as conn:
        conn.execute("BEGIN")
        stored = {r["request_id"]: dict(r) for r in conn.execute("SELECT * FROM vectors")}
        held = {r["request_id"]: r["version"] for r in conn.execute("SELECT * FROM held")}
        cursor = conn.execute("SELECT seq FROM cursor").fetchone()[0]
        conn.execute("COMMIT")
    with relational.reading() as conn:
        last = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM changes").fetchone()[0]
        seqs = [r[0] for r in conn.execute("SELECT seq FROM files ORDER BY seq")]
        newest_quarantined = dict(
            conn.execute(
                "SELECT request_id, MAX(version) FROM quarantine"
                " WHERE request_id IS NOT NULL GROUP BY request_id"
            ).fetchall()
        )

    for rid, version in newest_quarantined.items():
        if rid not in records or version > records[rid]["version"]:
            problems.add(Problem("record_behind_source", rid))

    if cursor < last:
        problems.add(Problem("index_behind"))
    if seqs:
        for missing in sorted(set(range(1, seqs[-1] + 1)) - set(seqs)):
            problems.add(Problem("extract_missing", seq=missing))

    for rid, record in records.items():
        body = None if record["deleted"] else {f: record[f] for f in FIELDS}
        if content_hash(body) != record["content_hash"]:
            problems.add(Problem("record_tampered", rid))
        if record["deleted"]:
            continue
        vector = stored.get(rid)
        if vector is None:
            code = "held_for_pii" if held.get(rid) == record["version"] else "vector_missing"
            problems.add(Problem(code, rid))
            continue
        if (
            vector["version"] != record["version"]
            or vector["content_hash"] != record["content_hash"]
        ):
            problems.add(Problem("vector_stale", rid))
        if any(vector[k] != record[k] for k in ("region", "procedure_code", "status")):
            problems.add(Problem("vector_metadata_drift", rid))
        if vector["embedder"] != EMBEDDER:
            problems.add(Problem("vector_embedder", rid))
        if vector["text"] != masked_text(record, roster)[0]:
            problems.add(Problem("vector_text_mismatch", rid))
        if not _vector_ok(vector["vec"], vector["text"]):
            problems.add(Problem("vector_corrupt", rid))

    for rid, vector in stored.items():
        record = records.get(rid)
        if record is None or record["deleted"]:
            problems.add(Problem("vector_orphan", rid))
        if residue(vector["text"], roster):
            problems.add(Problem("pii_in_index", rid))
    return sorted(problems)


def repair(
    relational: RelationalStore,
    vectors: VectorStore,
    roster: Roster,
    problems: list[Problem],
) -> list[Problem]:
    """Rebuild every vector a problem names, from the relational side. Returns what is left."""
    ids = sorted({p.request_id for p in problems if p.code in VECTOR_PROBLEMS and p.request_id})
    records = relational.records()
    with vectors.transaction() as conn:
        for rid in ids:
            record = records.get(rid)
            if record is None:
                conn.execute("DELETE FROM vectors WHERE request_id = ?", (rid,))
            else:
                write_vector(conn, record, roster)
    return reconcile(relational, vectors, roster)
